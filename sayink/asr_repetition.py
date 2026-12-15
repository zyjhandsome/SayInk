"""Pure-Python detection and folding of stuck ASR decoder repetition loops.

Kept free of Qt and NumPy so ``polish_fidelity``, ``transcript_refiner`` and
offline benchmarks can import it without native UI or audio dependencies.
"""

from __future__ import annotations

import re

REPEATED_ASR_UNIT = re.compile(r"(.{1,24}?)\1{7,}")

FILLER_REPEAT_MIN = 8
ONE_CHAR_FILLERS = frozenset("对嗯啊呃哦")
MULTI_CHAR_FILLERS = ("那个", "这个", "就是", "然后")
FILLER_SEPARATORS = frozenset("，,、。！？!?；;：:….．~～·")

PHRASE_REPEAT_MIN = 8
GLUED_PHRASE_REPEAT_MIN = 6
MAX_PHRASE_LOOP_CHARS = 24
SENTENCE_END_CHARS = frozenset("。！？!?；;.．\r\n")
CLAUSE_PUNCT_SEPARATORS = frozenset("，,、：:…~～·")
UNIT_STOP_CHARS = SENTENCE_END_CHARS | CLAUSE_PUNCT_SEPARATORS
PHRASE_LOOP_SEPARATORS = frozenset(" \t，,、：:…~～·")
EXPRESSIVE_REPEAT_CHARS = frozenset("哈呵嘿嘻呜啦哇喵汪咚哒嘟啪哗嗡哼哟噢喔唉哎")
INTERNAL_UNIT_SPACES = frozenset(" \t")


def _is_speech_char(ch: str) -> bool:
    return ch.isalnum()


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _sep_end(text: str, start: int) -> int:
    i = start
    limit = len(text)
    while i < limit and (text[i].isspace() or text[i] in FILLER_SEPARATORS):
        i += 1
    return i


def _phrase_sep_end(text: str, start: int) -> int:
    i = start
    limit = len(text)
    while i < limit and text[i] in PHRASE_LOOP_SEPARATORS:
        i += 1
    return i


def _filler_at(text: str, index: int) -> str:
    for filler in MULTI_CHAR_FILLERS:
        if text.startswith(filler, index):
            return filler
    char = text[index]
    return char if char in ONE_CHAR_FILLERS else ""


def filler_run_at(text: str, index: int) -> tuple[int, str, int, str, str] | None:
    """A consecutive filler run starting at ``index``."""
    filler = _filler_at(text, index)
    if not filler:
        return None
    limit = len(text)
    count = 0
    pos = index
    separator = ""
    while pos < limit and text.startswith(filler, pos):
        count += 1
        last_filler_end = pos + len(filler)
        end = _sep_end(text, last_filler_end)
        this_sep = text[last_filler_end:end]
        if end < limit and text.startswith(filler, end):
            if this_sep and not separator:
                separator = this_sep
            pos = end
            continue
        trailing = this_sep if count >= FILLER_REPEAT_MIN else ""
        stop = end if trailing else last_filler_end
        return stop, filler, count, separator, trailing
    return None


def max_filler_repeat(text: str) -> int:
    best = 0
    index = 0
    limit = len(text)
    while index < limit:
        run = filler_run_at(text, index)
        if run is None:
            index += 1
            continue
        stop, _filler, count, _separator, _trailing = run
        if count > best:
            best = count
        index = stop if stop > index else index + 1
    return best


def _phrase_min_repeats(speech_chars: list[str], any_sep: bool) -> int:
    if any_sep or len(speech_chars) < 2:
        return PHRASE_REPEAT_MIN
    if all(ch.isascii() for ch in speech_chars):
        return PHRASE_REPEAT_MIN
    return GLUED_PHRASE_REPEAT_MIN


def _is_exempt_loop_unit(unit: str, speech_chars: list[str]) -> bool:
    if unit in ONE_CHAR_FILLERS or unit in MULTI_CHAR_FILLERS:
        return True
    if all(c.isdigit() for c in speech_chars):
        return True
    return all(c in EXPRESSIVE_REPEAT_CHARS for c in speech_chars)


def _valid_phrase_start(text: str, index: int) -> bool:
    if index >= len(text) or not _is_speech_char(text[index]):
        return False
    if not _is_ascii_alnum(text[index]) or index == 0:
        return True
    return not _is_ascii_alnum(text[index - 1])


def _starts_unit_at(text: str, unit: str, pos: int) -> bool:
    return pos < len(text) and text[pos] == unit[0] and text.startswith(unit, pos)


def _breaks_ascii_word(text: str, unit: str, unit_end: int, *, ends_ascii: bool) -> bool:
    if not ends_ascii or unit_end >= len(text):
        return False
    if not _is_ascii_alnum(text[unit_end]):
        return False
    return not text.startswith(unit, unit_end)


def _valid_glued_ascii_end(text: str, last_unit_end: int, *, ends_ascii: bool, any_sep: bool) -> bool:
    if not ends_ascii or any_sep or last_unit_end >= len(text):
        return True
    return not _is_ascii_alnum(text[last_unit_end])


def _scan_unit_repeats(
    text: str,
    index: int,
    unit: str,
    speech_chars: list[str],
    *,
    ends_ascii: bool,
) -> tuple[int, str, int, str, str] | None:
    u_len = len(unit)
    pos = index
    count = 0
    any_sep = False
    first_sep = ""
    last_unit_end = index + u_len
    last_sep_end = last_unit_end
    while _starts_unit_at(text, unit, pos):
        unit_end = pos + u_len
        if _breaks_ascii_word(text, unit, unit_end, ends_ascii=ends_ascii):
            break
        count += 1
        last_unit_end = unit_end
        next_pos = _phrase_sep_end(text, unit_end)
        last_sep_end = next_pos
        if not _starts_unit_at(text, unit, next_pos):
            break
        this_sep = text[unit_end:next_pos]
        if this_sep:
            any_sep = True
            if not first_sep:
                first_sep = this_sep
        pos = next_pos

    if not _valid_glued_ascii_end(text, last_unit_end, ends_ascii=ends_ascii, any_sep=any_sep):
        return None
    if count < _phrase_min_repeats(speech_chars, any_sep):
        return None
    trailing = text[last_unit_end:last_sep_end]
    stop = last_sep_end if trailing else last_unit_end
    return stop, unit, count, first_sep, trailing


def phrase_run_at(text: str, index: int) -> tuple[int, str, int, str, str] | None:
    """A consecutive intra-clause phrase loop starting at ``index``."""
    if not _valid_phrase_start(text, index):
        return None

    speech_chars: list[str] = []
    for u_end in range(index + 1, len(text) + 1):
        ch = text[u_end - 1]
        if ch in UNIT_STOP_CHARS:
            break
        if not _is_speech_char(ch):
            if ch in INTERNAL_UNIT_SPACES:
                continue
            break
        speech_chars.append(ch)
        if len(speech_chars) > MAX_PHRASE_LOOP_CHARS:
            break
        unit = text[index:u_end]
        if _is_exempt_loop_unit(unit, speech_chars):
            continue
        if not _starts_unit_at(text, unit, _phrase_sep_end(text, u_end)):
            continue
        matched = _scan_unit_repeats(
            text,
            index,
            unit,
            speech_chars,
            ends_ascii=_is_ascii_alnum(ch),
        )
        if matched is not None:
            return matched
    return None


def has_phrase_loop(text: str) -> bool:
    if not text:
        return False
    index = 0
    limit = len(text)
    while index < limit:
        filler_run = filler_run_at(text, index)
        if filler_run is not None and filler_run[2] >= FILLER_REPEAT_MIN:
            return True
        if phrase_run_at(text, index) is not None:
            return True
        index += 1
    return False


def compress_asr_filler_loops(text: str) -> str:
    """Shorten a stuck filler loop; keep a normal-length remnant."""
    if not text or max_filler_repeat(text) < FILLER_REPEAT_MIN:
        return text
    pieces: list[str] = []
    index = 0
    limit = len(text)
    changed = False
    while index < limit:
        run = filler_run_at(text, index)
        if run is None:
            pieces.append(text[index])
            index += 1
            continue
        stop, filler, count, separator, trailing = run
        if count >= FILLER_REPEAT_MIN:
            keep = 3 if len(filler) == 1 else 2
            pieces.append(separator.join([filler] * keep) + trailing)
            changed = True
        else:
            pieces.append(text[index:stop])
        index = stop if stop > index else index + 1
    return "".join(pieces) if changed else text


def compress_asr_repetition_loops(text: str) -> str:
    """Collapse stuck ASR filler and intra-clause phrase loops."""
    if not text or not has_phrase_loop(text):
        return text
    pieces: list[str] = []
    index = 0
    limit = len(text)
    changed = False
    while index < limit:
        filler_run = filler_run_at(text, index)
        if filler_run is not None and filler_run[2] >= FILLER_REPEAT_MIN:
            stop, filler, _count, separator, trailing = filler_run
            keep = 3 if len(filler) == 1 else 2
            pieces.append(separator.join([filler] * keep) + trailing)
            changed = True
            index = stop if stop > index else index + 1
            continue
        phrase_run = phrase_run_at(text, index)
        if phrase_run is not None:
            stop, unit, _count, _separator, trailing = phrase_run
            pieces.append(unit + trailing)
            changed = True
            index = stop if stop > index else index + 1
            continue
        pieces.append(text[index])
        index += 1
    return "".join(pieces) if changed else text
