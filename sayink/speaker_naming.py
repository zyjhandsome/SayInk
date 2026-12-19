"""Conservative, local speaker labels backed by explicit source introductions.

Voice clustering identifies groups, not legal identities. Neither a participant
list, a passing mention nor a model's suggested name establishes who spoke.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from sayink.minutes_prompts import TranscriptLine

_SURNAMES = frozenset(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐"
    "费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于傅皮卞齐康伍余元卜顾孟平黄"
    "和穆萧尹姚邵汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁"
    "杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌"
    "霍虞万支柯管卢莫经房裘缪干解应宗丁宣邓郁单杭洪包诸左石崔吉龚程"
    "邢裴陆荣翁荀羊甄曲封芮储靳段富巫乌焦巴牧山谷车侯全班仰秋仲伊宫"
    "宁仇栾甘厉戎祖武符刘景詹束龙叶幸司韶黎乔苍双闻莘党翟谭贡劳姬申"
    "扶堵冉宰郦雍璩桑桂濮牛寿通边燕尚农温庄晏柴瞿阎连茹习艾鱼容向古"
    "易廖庾终暨居衡步都耿满弘匡文寇广禄阙东欧殳沃利蔚越夔隆师巩聂晁"
    "勾敖冷辛阚简饶曾关蒯查竺权逯盖益桓公肖涂覃冼邝池苟辜鄢牟禤区朴"
)
_COMPOUND_SURNAMES = (
    "欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公孙", "慕容", "司徒", "司空", "夏侯",
    "万俟", "长孙", "宇文", "鲜于", "闾丘", "端木", "轩辕", "呼延",
)
_NAME = r"[\u4e00-\u9fff]{2,4}|[A-Z][a-z]+(?:[ -][A-Z][a-z]+){0,2}"
_INTRO = re.compile(
    r"(?:^|[，,。.!！；;、\n])\s*(?:(?:大家好|各位好|你好|您好|嗯|啊|好的)[，,、！!。\s]*)*"
    r"(?:我叫|我的名字(?:是|叫)|我是|我这边是)[\s：:]*"
    rf"(?P<name>{_NAME})(?=$|[，,。.!！；;、\s])"
)
_EN_INTRO = re.compile(
    r"(?:^|[,.!;\n])\s*(?i:(?:hello[,! ]+|hi[,! ]+)?my name is )"
    r"(?P<name>[A-Za-z]{2,}(?:[ -](?:[A-Z][a-z]+|[A-Z]{2,})){0,2})(?=$|[,.!\s])"
)
_DENIAL = re.compile(rf"(?:我不叫|我不是)\s*(?P<name>{_NAME})(?=$|[，,。.!！；;、\s])")
_WORD_UNSAFE = re.compile(
    r"假设|假如|假定|如果|可能|也许|好像|比如|举例|举个例子|例如|比如说|比方说|扮演|台词|原话|转述|自称|"
    r"他说|她说|他说过|她说过|不对|更正|纠正|对吧|是吧|对不对|是吗"
)
_PUNCT_UNSAFE = re.compile(r"[\"“”‘’「」『』《》？?]")
_READ_ALOUD = re.compile(r"读一下.{0,16}介绍|代读")
_REPORTED = re.compile(
    r"(?:说|说过|讲过|表示|提到|写着|写道|转告)[，,:：]"
    r"|(?:邮件|消息|信)里"
    r"|据.{0,12}说"
    r"|(?:他|她)介绍说?"
    r"|\b(?:said|says|wrote|quoted|example|pretend|imagine|according to|her email)\b",
    re.IGNORECASE,
)
_CLAUSE_DELIM = re.compile(r"([，,。.!！；;、\n？?]+)")
_CLAUSES = re.compile(r"[，,。.!！；;、\n]+")
_BARE_NAME = re.compile(rf"(?:{_NAME})")
_SPELLING = re.compile(r"^(?P<char>[\u4e00-\u9fff])(?:是|就是)(?P<word>[\u4e00-\u9fff]{2,6})的(?P=char)$")
_SHORT_SPELLING = re.compile(r"^(?P<word>[\u4e00-\u9fff]{2,6})的(?P<char>[\u4e00-\u9fff])$")
_SPELLING_GAP_MS = 30_000
_NON_NAMES = re.compile(
    r"负责|经理|老师|总|助理|主任|同事|先生|女士|用户|客户|系统|公司|项目|测试|王者|主人|"
    r"中国|北京|上海|深圳|广州|杭州|成都|武汉|南京|开发|工程|管理员|明天|今天|昨天|刚才|现在|"
    r"高兴|高管|明白|清楚|全职|兼职|正式|临时|实习|外包|驻场|远程|线上|线下|主持|记录|旁听|"
    r"列席|代表|本人|自己|个人|甲方|乙方|运营|产品|设计|前端|后端|法务|财务|人事|行政|销售|"
    r"市场|客服|组长|院长|校长|局长|处长|科长|部长|会长|秘书长|董事长|班长|店长|厂长|"
    r"顾问|专家|博士|教授|同学|朋友|家属|党员|群众|同意|赞成|反对|确定|认真|"
    r"正常|随便|方便|可以|准备|开始|结束"
)


# A self-introduction that merely starts with a surname character is still a
# role, particle phrase, or origin (程序员、江西人、我是明白的). Auto-naming would rather miss a name.
_ROLE_ENDINGS = (
    "人", "员", "生", "师", "工", "头", "党", "医", "兵", "贩", "栈", "手", "官",
    "的", "地", "得", "了", "着", "过", "吗", "呢", "吧", "啊", "呀", "嘛", "哦", "噢", "哈", "呐",
)
_NOT_PERSONAL_NAMES = frozenset({"司机", "房东", "黄牛", "路人", "全栈", "明白", "全职", "兼职", "正式"})


_ASCII_NON_NAMES = frozenset(
    name.casefold()
    for name in (
        "DeepSeek", "SayInk", "Windows", "Python", "Assistant", "Unknown", "None", "Null",
        "not", "no", "never", "a", "an", "the", "on", "in", "at", "of", "to", "for", "with",
        "by", "as", "this", "that", "it", "what", "where", "how", "who", "my", "your", "his",
        "her", "our", "their", "written", "listed", "printed", "spelled", "spelt", "missing",
        "redacted", "confidential", "private", "secret", "irrelevant", "important", "test", "also",
        "actually", "just", "still", "only", "already", "usually", "now", "here", "there", "being",
    )
)


def _display_en_name(name: str) -> str:
    """ASR often changes the case of an English self-introduction. Keep mixed case as spoken."""
    if name.isascii() and (name.islower() or name.isupper()):
        return name.title()
    return name


def _plausible_name(name: str) -> bool:
    if name.isascii():
        return name.split()[0].casefold() not in _ASCII_NON_NAMES
    if _NON_NAMES.search(name) or name in _NOT_PERSONAL_NAMES or name.endswith(_ROLE_ENDINGS):
        return False
    if name.startswith(_COMPOUND_SURNAMES):
        return len(name) in (3, 4)
    return len(name) in (2, 3) and name[0] in _SURNAMES


def _one_character_change(old: str, new: str) -> str:
    if old.isascii() or new.isascii() or len(old) != len(new):
        return ""
    changes = [after for before, after in zip(old, new, strict=True) if before != after]
    return changes[0] if len(changes) == 1 else ""


def _spelled_names(text: str, introduced: set[str], context: set[str]) -> tuple[set[str], dict[str, str], bool]:
    """A repeated full name plus explicit character spelling can resolve ASR.

    Never guess homophones: all but one character must agree with the recent
    self-introduction, and the changed character must be explicitly explained.
    A repeated, unexplained variant remains a conflict rather than a correction.
    """
    repeated = set(introduced)
    bare_names = set()
    chars = set()
    for clause in _CLAUSES.split(text):
        clause = clause.strip()
        if _BARE_NAME.fullmatch(clause) and _plausible_name(clause):
            repeated.add(clause)
            bare_names.add(clause)
        spelling = _SPELLING.fullmatch(clause) or _SHORT_SPELLING.fullmatch(clause)
        if spelling and spelling.group("char") in spelling.group("word"):
            chars.add(spelling.group("char"))
    related = {name for name in repeated if any(name == old or _one_character_change(old, name) for old in context)}
    targets = {name for name in related if any(_one_character_change(old, name) in chars for old in context)}
    # More than one possible corrected full name is still ambiguous.
    corrections = {}
    ambiguous = len(related & bare_names) > 1 or bool(chars and related and not any(chars <= set(name) for name in related))
    if len(targets) == 1 and not ambiguous:
        target = next(iter(targets))
        corrections = {old: target for old in context if _one_character_change(old, target) in chars}
    return related, corrections, ambiguous


def _split_clauses(text: str) -> list[str]:
    parts = _CLAUSE_DELIM.split(text)
    clauses: list[str] = []
    index = 0
    while index < len(parts):
        body = parts[index]
        delim = parts[index + 1] if index + 1 < len(parts) else ""
        piece = f"{body}{delim}".strip()
        if piece:
            clauses.append(piece)
        index += 2
    return clauses


def _clause_is_reported(clause: str) -> bool:
    return bool(_REPORTED.search(clause) or _WORD_UNSAFE.search(clause))


def _intro_names_in_clause(clause: str) -> set[str]:
    names: set[str] = set()
    for pattern in (_INTRO, _EN_INTRO):
        for match in pattern.finditer(clause):
            name = match.group("name")
            if pattern is _EN_INTRO:
                name = _display_en_name(name)
            if _plausible_name(name):
                names.add(name)
    return names


def _scan_introductions(text: str) -> tuple[set[str], set[str]]:
    """Safe self-introductions, plus names seen only inside reported or example speech.

    A short greeting between a read-aloud and a name stays inside that context
    until the sentence ends. A question or quotation in another sentence does
    not discard a later introduction.
    """
    text = re.sub(r'“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)', " ", text)
    clauses = _split_clauses(text)
    found: set[str] = set()
    rejected: set[str] = set()
    reported = False
    for index, clause in enumerate(clauses):
        if index and re.search(r"[。.!！；;？?\n]", clauses[index - 1][-1:]):
            reported = False
        if _REPORTED.search(clause) or _READ_ALOUD.search(clause) or _clause_is_reported(clause):
            reported = True
        names = _intro_names_in_clause(clause)
        if reported or _PUNCT_UNSAFE.search(clause) or _clause_is_reported(clause):
            rejected.update(names)
            continue
        if not names:
            continue
        previous = clauses[index - 1] if index else ""
        following = clauses[index + 1] if index + 1 < len(clauses) else ""
        if (_clause_is_reported(previous) or _REPORTED.search(previous) or _READ_ALOUD.search(previous)
                or _clause_is_reported(following)):
            rejected.update(names)
            continue
        found.update(names)
    rejected.difference_update(found)
    return found, rejected


def _safe_introductions(text: str) -> set[str]:
    return _scan_introductions(text)[0]


class SpeakerReview(NamedTuple):
    groups: int
    named: int
    unnamed: int
    pending_segments: int
    conflicts: tuple[str, ...]


def introduction_candidates(lines: Sequence[TranscriptLine]) -> dict[int, tuple[str, ...]]:
    """Names heard inside reported or example speech. They are not applied until confirmed."""
    found: dict[int, list[str]] = defaultdict(list)
    for line in lines:
        if int(line.speaker_id) <= 0:
            continue
        _safe, rejected = _scan_introductions(line.text)
        for name in rejected:
            bucket = found[int(line.speaker_id)]
            if name not in bucket:
                bucket.append(name)
    return {sid: tuple(names) for sid, names in found.items()}


def introduction_conflicts(
    lines: Sequence[TranscriptLine], names: Mapping[int, str] | None = None,
) -> tuple[str, ...]:
    """Names claimed by more than one voice group. Those groups stay numbered."""
    owners: dict[str, set[int]] = defaultdict(set)
    for line in lines:
        if int(line.speaker_id) <= 0 or {"overlap", "unlearnable"}.intersection(str(line.review or "").split(",")):
            continue
        for name in _safe_introductions(line.text):
            owners[name.casefold()].add(int(line.speaker_id))
    labels = {}
    for line in lines:
        for name in _safe_introductions(line.text):
            labels.setdefault(name.casefold(), name)
    stored = {int(sid): str(label or "").strip() for sid, label in (names or {}).items()}
    unresolved = []
    for key, sids in sorted(owners.items()):
        if len(sids) <= 1:
            continue
        assigned = [stored.get(sid, "") for sid in sids]
        if assigned and all(assigned) and len(set(assigned)) == len(assigned):
            continue
        unresolved.append(labels[key])
    return tuple(unresolved)


def summarize_speakers(lines: Sequence[TranscriptLine], names: Mapping[int, str] | None = None) -> SpeakerReview:
    labels = {int(sid): str(name).strip() for sid, name in (names or {}).items() if str(name or "").strip()}
    groups = {int(line.speaker_id) for line in lines if int(line.speaker_id) > 0}
    named = {sid for sid in groups if labels.get(sid)}
    pending = sum(
        1 for line in lines
        if {"overlap", "unlearnable"}.intersection(str(getattr(line, "review", "") or "").split(","))
    )
    return SpeakerReview(
        groups=len(groups),
        named=len(named),
        unnamed=len(groups - named),
        pending_segments=pending,
        conflicts=introduction_conflicts(lines, labels),
    )


def speaker_review_has_issues(review: SpeakerReview) -> bool:
    """Something the user still has to name, check, or resolve."""
    return review.unnamed > 0 or review.pending_segments > 0 or bool(review.conflicts)


def format_speaker_review(
    review: SpeakerReview, *, offer_generate: bool = True, generate_label: str | None = "继续生成纪要",
) -> str:
    if review.groups <= 0 and review.pending_segments <= 0:
        return ""
    text = (
        f"本次会议共识别到 {review.groups} 位发言人。"
        f"已识别姓名 {review.named} 人 · 待命名 {review.unnamed} 人 · 归属待核对 {review.pending_segments} 段。"
    )
    if offer_generate:
        text += "可点「核对发言人」查看文字稿，或点「纠正发言人」改一句。"
        if generate_label:
            text += f"也可以点「{generate_label}」。"
    if review.conflicts:
        joined = "、".join(f"「{name}」" for name in review.conflicts)
        text += f"{joined}在多组自报中出现，已保留各自编号。"
    return text


def affected_speaker_name_changes(before: Mapping[int, str], after: Mapping[int, str]) -> str:
    parts: list[str] = []
    for sid in sorted(set(before) | set(after)):
        old = str(before.get(sid) or "").strip()
        new = str(after.get(sid) or "").strip()
        if old == new:
            continue
        parts.append(f"说话人{sid}由「{old or '编号'}」变为「{new or '编号'}」")
    if not parts:
        return ""
    return "受影响的组：" + "；".join(parts) + "。"


def speaker_intro_conflict(lines: Sequence[TranscriptLine], speaker_id: int, current_name: str) -> str:
    """The self-reported name when it disagrees with the name the user locked."""
    current = (current_name or "").strip()
    if not current:
        return ""
    base = current.split("（", 1)[0].strip()
    if base and base != current:
        current_names = {current, base}
    else:
        current_names = {current}
    introduced: set[str] = set()
    for line in lines:
        if int(line.speaker_id) != int(speaker_id):
            continue
        if {"overlap", "unlearnable"}.intersection(str(getattr(line, "review", "") or "").split(",")):
            continue
        introduced.update(_safe_introductions(line.text))
    if len(introduced) != 1:
        return ""
    name = next(iter(introduced))
    return "" if name in current_names else name


def contains_naming_evidence(text: str) -> bool:
    """Only introductions, denials and spelled or repeated names can change an inferred name."""
    if _DENIAL.search(text) or _safe_introductions(text):
        return True
    for part in _CLAUSES.split(text):
        clause = part.strip()
        if (_SPELLING.fullmatch(clause) or _SHORT_SPELLING.fullmatch(clause)
                or (_BARE_NAME.fullmatch(clause) and _plausible_name(clause))):
            return True
    return False


def introduction_replaced(before: str, after: str) -> bool:
    """True when an edit changes the self-reported name rather than ordinary wording."""
    old = _safe_introductions(before or "")
    new = _safe_introductions(after or "")
    return bool(old and new and old != new)


def infer_speaker_names(
    lines: Sequence[TranscriptLine], *, manual_names: Mapping[int, str] | None = None,
    evidence: dict[int, list[str]] | None = None,
) -> dict[int, str]:
    """Return only unique, uncontradicted introductions from original ASR text.

    A named addressee followed by 'yes' is deliberately insufficient. Multiple
    names within one voice group, or one name in multiple groups, are ambiguous;
    do not merge voice groups or choose a winner. Manual labels always win.
    """
    candidates: dict[int, set[str]] = defaultdict(set)
    denied: dict[int, set[str]] = defaultdict(set)
    ambiguous_speakers: set[int] = set()
    previous_line: TranscriptLine | None = None
    previous_names: set[str] = set()
    for line in lines:
        if line.speaker_id <= 0 or {"overlap", "unlearnable"}.intersection(line.review.split(",")):
            previous_line, previous_names = None, set()
            continue
        text = line.text.strip()
        denied[line.speaker_id].update(m.group("name") for m in _DENIAL.finditer(text))
        introduced = _safe_introductions(text)
        context = set(introduced)
        if (previous_line is not None and previous_line.speaker_id == line.speaker_id
                and 0 <= line.offset_ms - previous_line.offset_ms <= _SPELLING_GAP_MS):
            context.update(previous_names)
        known = candidates[line.speaker_id] | introduced
        related, corrections, ambiguous = _spelled_names(text, introduced, known) if known else (set(), {}, False)
        # Stale or interrupted evidence may expose a conflict, but cannot
        # silently correct a name across an unrelated intervening turn.
        corrections = {old: name for old, name in corrections.items() if old in context}
        if evidence is not None and (introduced or corrections):
            sources = evidence.setdefault(line.speaker_id, [])
            if text not in sources:
                sources.append(text)
        if ambiguous:
            ambiguous_speakers.add(line.speaker_id)
        names = candidates[line.speaker_id]
        names.update(introduced | related)
        for old, corrected in corrections.items():
            names.discard(old)
            names.add(corrected)
        previous_names = {corrections.get(name, name) for name in context | related} if related and context else set()
        previous_line = line

    raw_manual = dict(manual_names or {})
    owners: dict[str, set[int]] = defaultdict(set)
    for sid, names in candidates.items():
        for name in names:
            owners[name.casefold()].add(sid)
    for sid, name in raw_manual.items():
        stripped = str(name or "").strip()
        if stripped:
            owners[stripped.casefold()].add(sid)
    return {
        sid: next(iter(names))
        for sid, names in candidates.items()
        if len(names) == 1
        and next(iter(names)).casefold() not in {d.casefold() for d in denied[sid]}
        and sid not in ambiguous_speakers
        and len(owners[next(iter(names)).casefold()]) == 1
        and sid not in raw_manual
    }
