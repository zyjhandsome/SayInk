# Proposal

## Why

生成会议纪要时，「我的笔记」是用户手写提纲，默认应随文字稿用于整理。当前首次确认把是否发送笔记做成弹窗勾选，用户不容易理解，且一次选择会改写全局开关。需要改成默认发送、确认时直接披露，并保留设置里的排除开关。

## What Changes

- 首次向远端生成纪要的确认框不再提供「发送时包含『我的笔记』」勾选。
- 确认文案按当前设置披露是否发送「我的笔记」；本场或本批没有笔记时，不把笔记列入本场发送清单。
- 确认动作不再改写 `meeting.send_user_notes`。已保存为关闭的配置保持关闭。
- 设置页保留「向远端模型发送『我的笔记』」，作为事后总开关。
- 更新 README 与相关回归测试。关闭后排队任务不带笔记、原文精整不带笔记、本机模型不受影响、不发送音频等既有边界保持不变。

## Capabilities

### New Capabilities

- `meeting-minutes-notes-consent`: 远端会议纪要生成时，「我的笔记」的默认发送、确认披露与排除开关。

### Modified Capabilities

- （无。现有主规格未覆盖这项纪要外发确认行为。）

## Impact

- `sayink/ui/meeting_workspace_chrome.py`：确认弹窗文案与返回值
- `sayink/ui/meeting_page_delegates.py`：确认后不再用弹窗改写笔记开关
- `sayink/ui/meeting_page.py`、`sayink/ui/meeting_speaker_actions.py`：传入本场/本批会议以便判断是否有笔记
- `sayink/ui/settings_pages/polish.py`、`sayink/ui/settings_window.py`：设置说明与自动生成确认文案
- `README.md` 与相关测试

---

# 远端纪要默认发送我的笔记：需求与代码事实简报

## 意图

### 目标与成功标准

- 目标：远端生成纪要时默认发送「我的笔记」；首次确认直接说明发送范围；排除改由设置开关完成；已关闭的用户配置保持关闭。
- 可观察的成功结果：
  - 默认开启时，确认框写明将发送「我的笔记」，请求携带笔记。
  - 开关关闭时，确认框写明不发送，请求不含笔记。
  - 确认框不再出现「发送时包含『我的笔记』」勾选。
  - 确认不会把已关闭的开关改回开启。
  - 设置页仍可关闭该开关，关闭后排队中的远端任务不再带笔记。

### 边界与非目标

- 本次范围：纪要远端确认文案、默认披露、设置说明、README 与回归测试。
- 非目标：不改纪要提示词与笔记融合；不做单场「不含笔记」新开关；不改导出默认不含笔记；不自动打开已关闭配置。
- 禁止修改路径：`sayink/minutes_prompts.py`、`sayink/minutes_generator.py` 的融合逻辑；导出过滤逻辑。

## 代码事实

### 现状摘要

- `confirm_remote_ai_consent` 在纪要确认框加入原生 `QCheckBox("发送时包含「我的笔记」")`，勾选状态来自 `meeting.send_user_notes`。
- `_ask_remote_minutes` 在用户确认后把勾选结果写回 `meeting.send_user_notes` 和 `meeting.notes_choice_made`。
- `_resolve_include_notes` 要求远端开关开启，且该地址已确认到 `minutes_notes`。
- 设置页已有「向远端模型发送『我的笔记』」。关闭会写入 `notes_revoked_at`，排队任务不再带笔记。
- 出厂默认 `send_user_notes` 为 `True`。已保存的 `False` 会保持关闭。

### 可复用 / 需扩展 / 冲突

#### 可直接复用

- `meeting.send_user_notes`、`REMOTE_SCOPE_MINUTES` / `REMOTE_SCOPE_MINUTES_NOTES`
- `_resolve_include_notes`、关闭后的排队撤回
- 设置开关与自动生成确认

#### 需要扩展

- 确认框改为按设置披露，并接收本场/本批是否有笔记
- 确认后只记录地址与范围，不再用弹窗改写开关

#### 需求与现状冲突

- 现测试要求确认框提供勾选，且主文案不含「我的笔记」
- README 写「是否附带由弹窗勾选决定」

### 挂载点候选

| 优先级 | 路径/符号 | 理由 |
|---|---|---|
| 必选 | `sayink/ui/meeting_workspace_chrome.py` `confirm_remote_ai_consent` | 确认框文案与勾选 |
| 必选 | `sayink/ui/meeting_page_delegates.py` `_ask_remote_minutes` | 确认后写回开关与范围 |
| 必选 | `sayink/ui/meeting_page.py` `_generate` / `_generate_selected_meetings` | 单场与批量入口 |
| 必选 | `sayink/ui/meeting_speaker_actions.py` 批量重生成确认 | 另一处 `_ask_remote_minutes` 调用 |
| 必选 | `sayink/ui/settings_pages/polish.py` 开关说明 | 事后排除入口 |
| 备选 | `sayink/ui/settings_window.py` `_confirm_minutes_remote_host` | 自动生成确认已按开关披露，只需核对文案 |

### 波及线索

- 调用链：`MeetingPage._generate` / `_generate_selected_meetings` / `_continue_generate_minutes` → `_ask_remote_minutes` → `confirm_remote_ai_consent`
- 测试：`tests/test_opt_meeting_ui.py`、`tests/test_meeting_ux.py`、`tests/test_opt_hud_settings.py`、README 一致性测试
- 持久化：不新增配置键；不迁移已保存的 `send_user_notes=false`

### 质量画像与验收

| profile | required / not_required | 证据与验收 |
|---|---|---|
| functional | required | 确认披露、默认发送、关闭保持、空笔记不列入本场清单 |
| visual | required | 确认框无勾选；披露句可见。基线 `n/a`，用 `spec_assertion`：无「发送时包含」勾选，开启时出现「我的笔记」 |
| accessibility | not_required | 规格未单列无障碍场景 |
| performance | not_required | 无性能验收 |
| compatibility | required | 已保存关闭配置升级后仍关闭 |

visual 必测状态：默认开启且有笔记的单场确认框；开关关闭且有笔记的单场确认框。viewport 为桌面 Qt 对话框。差异规则：断言文案与控件有无，不做像素对比。证据路径：`openspec/changes/minutes-notes-default-disclosure/verification.md`。

### 证据表

| 类型 | 结论 | 证据 |
|---|---|---|
| 事实 | 确认框用原生勾选，状态来自 `send_user_notes` | `confirm_remote_ai_consent`，`meeting_workspace_chrome.py` 942-947 |
| 事实 | 确认后写回全局开关 | `_ask_remote_minutes`，`meeting_page_delegates.py` 164-166 |
| 事实 | 远端发送笔记需开关与 `minutes_notes` 范围 | `_resolve_include_notes`，`meeting_session.py` 4176-4192 |
| 事实 | 现测试要求勾选且主文案不含笔记 | `tests/test_opt_meeting_ui.py` 385-388 |
| 事实 | README 把附带笔记交给弹窗勾选 | `README.md` 108 |
| 决策 | 去掉勾选；已关闭配置保持关闭 | 用户确认按建议实施 |

## 消歧与闸门

### 开放问题清单

| 优先级 | 问题 | 代码事实背景 | 选项与影响（摘要） | 建议 | 状态 | 最终决策 |
|---|---|---|---|---|---|---|
| 必选 | 首次弹窗是否保留勾选 | 勾选会改写全局开关，且不易理解 | 保留并默认跟随设置 / 去掉改为披露 | 去掉勾选 | decided | 去掉勾选，改为按设置披露 |
| 必选 | 已关闭用户是否保持关闭 | 出厂默认开启，但关闭是明确排除 | 升级后一律打开 / 保持已保存关闭 | 保持关闭 | decided | 已保存关闭保持关闭 |

### 澄清完整性扫描

- 已检查的适用维度：默认值、确认交互、已有关闭配置、空笔记、设置排除、自动生成、原文精整、本机模型、音频不外发
- 由证据解决的缺失事实：勾选与设置是同一开关；确认会写回全局配置
- 新增开放问题及处理状态：两项均已由用户确认
- 明确不适用 / 不在范围的维度：提示词融合、导出默认、单场新开关
- 结论：无实质阻塞项

### 风险定级与闸门建议

- 建议车道/风险：High
- 命中的风险特征：隐私。变更远端纪要确认如何披露和授权「我的笔记」外发
- 未命中的高风险特征：无支付、无登录鉴权、无数据 schema 迁移、无破坏性删除
- 不确定点：无。已关闭配置不自动打开
- 闸门建议：High 规格闸门与实现闸门；用户已确认按建议实施
- 可用验证：现有 pytest 会议确认与设置测试
- 缺失验证：需改写依赖勾选的测试

### Explore 交接消费

N/A — 无 explore handoff

### 状态源与工件位置

- 后端：OpenSpec change
- 路径：`openspec/changes/minutes-notes-default-disclosure/`
<!-- delivery:gate-record:start -->
- 规格闸门：已批准 | user | 2026-12-20T05:15:40Z | sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47 | 接受警告：无 | 备注：用户确认去掉勾选、已关闭配置保持关闭，并要求启动优化修改
- 实现闸门：已批准 | user | 2026-12-20T05:15:48Z | sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47 | 接受警告：无 | 备注：High: 隐私披露变更；已关闭配置不自动打开；回滚为恢复确认勾选
<!-- delivery:gate-record:end -->
