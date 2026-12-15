"""Fidelity corpus for the polish guard: meaning changes fall back to raw text,
ordinary light edits keep the polished text."""

from __future__ import annotations

import pytest

from sayink.polish_fidelity import polish_looks_plausible, polish_rejection_reason

MEANING_CHANGED = [
    # negation dropped or flipped
    ("请不要删除文件。", "请删除文件。", "否定词丢失"),
    ("项目不能发布。", "项目可以发布。", "否定词丢失"),
    ("我还没有提交代码", "我已经提交代码了。", "否定词丢失"),
    ("千万别告诉他", "告诉他。", "否定词丢失"),
    ("I do not agree with this plan", "I agree with this plan.", "否定词丢失"),
    ("we can't ship today", "We can ship today.", "否定词丢失"),
    # numbers changed
    ("金额是100元。", "金额是900元。", "数字被改动"),
    ("会议定在3点半", "会议定在4点半。", "数字被改动"),
    ("版本号是2.0.8", "版本号是2.0.9。", "数字被改动"),
    ("预算大概1,200块", "预算大概12000块。", "数字被改动"),
    ("金额是100元。", "金额已经确认。", "数字被改动"),
    ("预算100元，备用金200元。", "预算100元。", "数字被改动"),
    ("今天新增0个错误。", "今天新增100个错误。", "数字被改动"),
    ("今天新增0个错误。", "今天新增错误。", "数字被改动"),
    ("预算100元。", "预算100元，备用金200元。", "数字被改动"),
    ("预算是100万不是10万", "预算是10万不是100万", "数字被改动"),
    ("今天开会讨论排期", "今天3点开会讨论排期", "数字被改动"),
    # Chinese numerals (FireRedASR2 writes them) count as numbers too
    ("会议预算是两千五百元", "会议预算是两千元。", "数字被改动"),
    ("截止日期是十月十五日", "截止日期是十月五日。", "数字被改动"),
    ("电话尾号是一三八零零", "电话尾号是13900。", "数字被改动"),
    ("我们打九折", "我们打折。", "数字被改动"),
    ("大概三万五", "大概三万。", "数字被改动"),
    # one of two negations dropped
    ("我不同意，也没准备好", "我不同意，也准备好了。", "否定词丢失"),
    ("不是方案A，而是方案B", "是方案A，不是方案B", "否定词错位"),
    # proper nouns replaced or translated away
    ("把代码推到GitHub上", "把代码推到代码仓库上。", "英文专名丢失"),
    ("这个API返回了错误", "这个接口返回了错误。", "英文专名丢失"),
    ("用AI写代码", "写代码。", "英文专名丢失"),
    ("用Python写", "用写。", "英文专名丢失"),
    ("打开Excel", "打开。", "英文专名丢失"),
    ("这个API很快", "这个rapid很快。", "英文专名丢失"),
    ("用iPhone15录的音", "用苹果手机录的音。", "数字被改动"),
    # answering instead of editing
    ("今天开会", "好的！以下是关于开会的建议：" + "内容" * 60, "长度异常"),
    ("你好", "你好！很高兴见到你，有什么可以帮你的吗？", "长度异常"),
    ("今天开会讨论方案", "好的，今天的会议将讨论方案，请问需要我准备什么材料吗？", "长度异常"),
    ("把这段话翻译成英文", "好的，这是翻译：Translate this.", "疑似应答而非编辑"),
    # summarising instead of editing
    ("那个我们今天下午要去讨论一下这个项目的进度安排", "好的。", "内容被大幅压缩"),
    ("我们今天下午要讨论项目的进度安排以及下个季度的人员配置问题", "讨论进度。", "内容被大幅压缩"),
]

LIGHT_EDITS = [
    ("嗯那个我觉得这个方案还行吧就是可能需要再优化一下", "我觉得这个方案还行，可能需要再优化一下。"),
    ("今天天气怎么样啊感觉还不错", "今天天气怎么样？感觉还不错。"),
    ("嗯这个不能这么做", "这个无法这么做。"),
    ("我们非常需要这个功能", "我们很需要这个功能。"),
    ("特别是识别率那一块", "尤其是识别率那一块。"),
    ("明天三点开会", "明天3点开会。"),
    ("一共是1000元", "一共是1,000元。"),
    ("一共是1000元", "总共是1,000元。"),
    ("会议预算是两千五百元", "会议预算是2500元。"),
    ("截止日期是十月十五日", "截止日期是10月15日。"),
    ("电话是一三八零零", "电话是13800。"),
    ("大概三四个人", "大概3到4个人。"),
    ("大概三万五", "大概35000。"),
    ("今年公司营收达到一亿五千万。", "今年公司营收达到15000万。"),
    ("今年公司营收达到一亿五千万。", "今年公司营收达到1.5亿。"),
    ("预算是一亿零五百万。", "预算是一亿零500万。"),
    ("转化率提升了三点五个百分点。", "转化率提升了3.5个百分点。"),
    ("这个项目预算二十万。", "这个项目预算20万。"),
    ("总投入一点五亿两千万。", "总投入1.5亿2000万。"),
    ("帮我优化一下这段代码", "帮我优化这段代码。"),
    ("我们一起开会", "我们开会。"),
    ("前一段尾巴", "润色后的全文"),
    ("千万别告诉他", "千万不要告诉他。"),
    ("不不不，我不去", "不，我不去。"),
    ("3点到5点开会", "3:00到5:00开会。"),
    ("新增0个错误", "新增0个错误。"),
    ("价格是100.00元", "价格是100元。"),
    ("１００个用户", "100个用户。"),
    ("我用python写了个脚本", "我用 Python 写了个脚本。"),
    ("把代码推到github上", "把代码推到 GitHub 上。"),
    ("用iPhone15录的音", "用 iPhone 15 录的音。"),
    ("I don't think so", "I do not think so."),
    ("uh so the API is down", "So the API is down."),
    ("", "任何内容"),
    # the raw text itself opens like an answer, or drops only filler
    ("好的那我们明天见", "好的，那我们明天见。"),
    ("行我们明天见", "好的，我们明天见。"),
    ("嗯嗯那个就是说呃我们明天下午三点在那个大会议室开会然后讨论一下这个季度的计划吧", "我们明天下午3点在大会议室开会，讨论这个季度的计划。"),
    ("所有可以解" + "都已" * 17, "所有可以解决。"),
]


@pytest.mark.parametrize("raw, polished, reason", MEANING_CHANGED)
def test_meaning_changes_fall_back_to_raw(raw, polished, reason):
    assert polish_rejection_reason(raw, polished) == reason
    assert polish_looks_plausible(raw, polished) is False


@pytest.mark.parametrize("raw, polished", LIGHT_EDITS)
def test_light_edits_keep_polished_text(raw, polished):
    assert polish_rejection_reason(raw, polished) == ""
    assert polish_looks_plausible(raw, polished) is True


@pytest.mark.parametrize("text", [
    "2024Q3的报告发给GitHub团队",
    "版本0GitHub已经上线",
    "3GPP标准和iPhone15都提到了",
])
def test_unchanged_text_with_digit_before_a_name_is_accepted(text):
    # The name tokenizer starts at the first letter, so a digit right before a
    # name (2024Q3) must not make the unchanged sentence "lose" that name.
    assert polish_rejection_reason(text, text) == ""
    assert polish_rejection_reason(text, text + "。") == ""


@pytest.mark.parametrize("raw, polished", [
    ("请不要删除文件", "请删除文件。"),
    ("预算100元，备用金200元", "预算100元。"),
])
def test_app_outputs_raw_when_polish_changes_meaning(raw, polished):
    from tests.helpers.app_harness import app_harness

    overrides = {
        "llm.enabled": True,
        "llm.api_url": "https://api.example.test/v1",
        "llm.api_key": "key",
        "llm.model_name": "gpt-test",
    }
    with app_harness(overrides) as h:
        app = h["app"]
        app._deliver_recognized_text(raw)
        app._on_polish_complete(polished)
        assert h["paster"].paste_async.call_args[0][0] == raw
