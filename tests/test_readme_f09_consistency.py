"""F09: README must match continuous transcription output and sticky notes revoke."""

from __future__ import annotations

from pathlib import Path


def _readme() -> str:
    return (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def test_readme_does_not_claim_continuous_transcription_only_writes_history():
    text = _readme()
    assert "持续转写只是把话写进历史" not in text
    assert "输入当前光标" in text
    assert "仅保存到历史" in text
    faq = text.split("**Q: 开会想要一份纪要，该用持续转写还是会议记录？**", 1)[1]
    answer = faq.split("**Q:", 1)[0]
    assert "结果去向" in answer
    assert "会议记录" in answer


def test_readme_notes_permission_is_sticky_after_revoke():
    text = _readme()
    assert "实时控制" not in text
    assert "重新开启只影响新任务" in text
    assert "向远端模型发送『我的笔记』" in text
