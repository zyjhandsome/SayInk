# Proposal

## Why

会后详情页展开「会议资料」后，参会人、议程、笔记和标记会与播放器、纪要挤在同一列，阅读区被压矮。资料仍要能补、能改、能找回，但不能再占用纪要阅读高度。

## What Changes

- 会后阅读页只保留「会议资料」一行摘要，不再在详情列内展开资料表单。
- 点开摘要后，用模态弹窗查看和修改参会人、议程、我的笔记和标记。
- 空资料时摘要条仍提示补充参会人、议程和我的笔记。
- 未保存或保存失败时自动打开该弹窗，并保留输入。
- 弹窗内点击标记会跳到文字稿对应时间，并关闭弹窗。
- 资料保存、离开拦截、生成前刷新、导出和纪要输入保持现有语义。
- 会中笔记、标记、开始卡选填项、远端发送范围不改。

## Capabilities

### New Capabilities

- `meeting-materials`: 会后会议资料的摘要入口、独立编辑、保存与找回。

### Modified Capabilities

- （无）

## Impact

- 会议页详情列布局：`sayink/ui/meeting_page.py`、`sayink/ui/meeting_workspace_chrome.py`
- 资料保存与离开：`sayink/ui/meeting_page_delegates.py`、`MeetingPage.try_leave`、`flush_all_drafts`、`unsaved_exit_draft`
- 可能新增或复用会议对话框：`sayink/ui/meeting_dialogs.py`
- 回归：`tests/test_audit_ui_meeting.py`、`tests/test_meeting_reliability.py`、`tests/test_meeting_ux.py`
- 产品说明：`README.md` 会后「会议资料」默认折叠表述

---

# 会后会议资料独立编辑：需求与代码事实简报

## 意图

### 目标与成功标准

- 目标：会后阅读页不再因展开会议资料而压缩纪要；用户仍能查看、补填和保存参会人、议程、我的笔记与标记。
- 可观察的成功结果：
  - 打开已结束会议时，详情列只显示一行「会议资料」摘要，播放器和纪要/文字稿阅读区不被资料表单挤占。
  - 点击摘要后，模态弹窗可改资料；保存成功后摘要更新。
  - 空资料时摘要条仍提示补充参会人、议程和我的笔记。
  - 未保存或保存失败时自动打开弹窗，输入保留，离开页面或生成纪要前仍会拦截。
  - 弹窗内点击标记会跳到对应文字稿时间，并关闭弹窗。
  - 会中笔记区、开始卡、纪要生成与远端披露行为不变。

### 边界与非目标

- 本次范围：会后详情页「会议资料」的摘要入口、模态编辑弹窗、未保存自动打开、标记跳转。
- 非目标：
  - 不取消会议文字稿与纪要生成。
  - 不删除会中笔记、标记和开始卡上的选填资料。
  - 不改远端纪要发送范围与「我的笔记」披露规则。
  - 不改资料字段的存储结构、导出内容和纪要提示词拼装。
- 禁止修改路径：`sayink/meeting_store.py` 资料字段语义、`sayink/minutes_prompts.py` 提示词契约、远端确认与 `meeting.send_user_notes`。

## 代码事实

### 现状摘要

会后详情列自上而下是标题、状态、会议资料、播放器、纪要/文字稿标签和正文。`MeetingPage._build_browse` 把资料做成可勾选按钮加滚动区；默认折叠。`show_materials` 在已结束会议上始终显示资料条，空资料时文案为「会议资料（补充参会人 / 议程 / 我的笔记）」。未保存笔记会自动展开。展开后 `_sync_materials_and_overlay` 把滚动区高度限制在页高 28%，且夹在 108–200px。`test_c10` 在 1024×680 与 880×580 下要求折叠时纪要区至少 200px，展开时至少 130px。

资料会进入纪要：`MeetingController` 构造 `MeetingContext` 时带上 `participants`、`agenda`、`notes_user` 和标记；`build_user_prompt` 把它们写入提示词。完整导出通过 `supplements_markdown` 附带议程、笔记和标记。会中笔记在实时页右侧，不走会后资料条。

保存路径仍绑在页面控件上：`_save_participants`、`_save_agenda`、`save_record_notes` 读取 `_participants_edit`、`_materials_agenda`、`_record_notes`。`try_leave`、`flush_all_drafts`、`unsaved_exit_draft` 都走这些保存函数。标记点击走 `_on_notes_link` → `_jump_to_transcript`。

会议页已有模态对话框，例如 `_SegmentTextDialog`，用于单段文字稿编辑，保存失败时保留草稿。

### 可复用 / 需扩展 / 冲突

#### 可直接复用

- 资料字段、自动保存、离开拦截、生成前 `flush_all_drafts`。
- 摘要文案拼装：`show_materials` 的参会人 / 议程 / 我的笔记 / 标记计数。
- 现有会议对话框主题与保存失败保留草稿的交互。
- 标记时间戳跳转。

#### 需要扩展

- 详情列不再内联展开资料表单。
- 摘要点击改为打开独立编辑层。
- 编辑层关闭、切会、离开、生成前仍要刷盘。
- 现有依赖 `_materials_toggle.click()` 和内联控件可见性的测试要改成新入口。
- README 会后「点击可展开」表述要改成新入口。

#### 需求与现状冲突

- README 与 `test_c10` 把「默认折叠、点击展开」写成现行行为。
- 审计 F11 要求会后能找回笔记和标记；入口可以换，找回能力不能丢。
- 未保存笔记目前靠自动展开露出草稿；若编辑层不自动打开，必须另有可见提示，否则会回到会后找不到笔记。

### 挂载点候选

| 优先级 | 路径/符号 | 理由 |
|---|---|---|
| 必选 | `sayink/ui/meeting_page.py` `MeetingPage._build_browse` | 资料条、播放器、标签页的现有堆叠位置 |
| 必选 | `sayink/ui/meeting_workspace_chrome.py` `show_materials` / `on_materials_toggled` | 摘要、显隐、未保存自动展开 |
| 必选 | `MeetingPage.try_leave` / `flush_all_drafts` / `unsaved_exit_draft` | 离开和生成前必须继续保存资料 |
| 必选 | `sayink/ui/meeting_page_delegates.py` `_save_participants` / `_save_agenda` | 参会人与议程写回 |
| 备选 | `sayink/ui/meeting_dialogs.py` | 已有会议模态对话框可复用 |
| 备选 | `MeetingPage._on_notes_link` | 标记跳转文字稿 |

### 波及线索

- 详情列高度：播放器仍留在阅读页；资料表单移出后，纪要区应恢复折叠态高度。
- 窄窗 compact 单栏：打开编辑层后仍要能回到列表，且不能丢草稿。
- 测试直接操作 `_participants_edit`、`_materials_agenda`、`_record_notes`；控件若迁出页面，测试要改入口，保存语义保持。
- `tests/test_readme_features.py` 在 `openspec/changes/` 存在未归档变更时会失败；这是仓库守卫，不是本需求行为。
- 不改 SQLite 字段，无数据迁移。

### 质量画像与验收

| profile | required / not_required | 证据与验收 |
|---|---|---|
| functional | required | 摘要入口、编辑保存、失败保留、离开拦截、生成前刷新、标记跳转 |
| visual | required | 会后详情页不再内联展开资料；阅读区不被资料表单压缩。新界面用 `spec_assertion`，基线 `n/a`。必测：已结束会议默认态、打开编辑层、保存后摘要、窄窗、深浅主题。判定：详情列无内联资料表单；编辑层含参会人、议程、我的笔记；有标记时可见标记。报告路径待 Plan 指定。 |
| accessibility | not_required | 规格暂不单列读屏场景；实现仍保留现有 accessibleName |
| performance | not_required | 不改长会议渲染路径 |
| compatibility | required | 旧会议资料仍能打开编辑；保存字段与导出内容不变 |

### 证据表

| 类型 | 结论 | 证据 |
|---|---|---|
| 事实 | 会后资料默认可折叠，展开后占用详情列高度 | `MeetingPage._build_browse`；`on_materials_toggled`；README 暂停与核对 |
| 事实 | 展开高度上限为页高 28%，夹在 108–200px | `_sync_materials_and_overlay` |
| 事实 | 展开后回归只要求纪要区至少 130px | `test_c10_materials_default_collapsed_and_zero_overlap_across_sizes` |
| 事实 | 资料进入纪要提示词和完整导出 | `MeetingContext`；`build_user_prompt`；`supplements_markdown` |
| 事实 | 未保存笔记会自动展开资料区 | `show_materials` |
| 事实 | 离开、生成前会保存参会人、议程和会后笔记 | `try_leave`；`flush_all_drafts` |
| 事实 | 标记点击跳到文字稿时间 | `_on_notes_link` |
| 事实 | 会议页已有保存失败保留草稿的模态编辑框 | `_SegmentTextDialog` |
| 推断 | 用户截图中的拥挤来自展开资料与播放器同列堆叠 | 用户截图 + 上述布局事实；未在本轮重开实机窗口复测 |
| 决策 | 会后资料改为摘要加独立编辑层 | 用户选定 explore 方向，并以「可以」确认推进 |
| 决策 | 编辑层用模态弹窗 | 「开放问题清单」第 1 项 |
| 决策 | 弹窗内点标记后跳转文字稿并关闭弹窗 | 「开放问题清单」第 2 项 |
| 决策 | 未保存或保存失败时自动打开弹窗 | 「开放问题清单」第 3 项 |
| 决策 | 空资料摘要条保留补充提示 | 「开放问题清单」第 4 项 |

## 消歧与闸门

### 开放问题清单

| 优先级 | 问题 | 代码事实背景 | 选项与影响（摘要） | 建议 | 状态 | 最终决策 |
|---|---|---|---|---|---|---|
| 必选 | 独立编辑层用哪种形态 | 现有会议编辑多用模态对话框；详情列是纵向堆叠 | 模态弹窗 / 非模态窗口 / 侧边抽屉 | 模态弹窗：与现有单段编辑一致，关闭后阅读区完整恢复 | decided | 模态弹窗 |
| 必选 | 编辑层打开时点击标记怎么处理 | 标记现在直接跳到文字稿时间 | 跳转并关闭编辑层 / 跳转但保持打开 / 只显示不跳转 | 跳转并关闭：标记的用途是定位原话 | decided | 跳到文字稿并关闭弹窗 |
| 必选 | 未保存或保存失败时是否自动打开编辑层 | 现在未保存笔记会自动展开资料区 | 自动打开 / 只在摘要条提示 | 自动打开：避免会后找不到未保存笔记 | decided | 自动打开弹窗，并保留未保存提示 |
| 必选 | 空资料时摘要条文案 | 空资料时现在提示补充参会人、议程和笔记 | 保留补充提示 / 只显示「会议资料」 | 保留补充提示：入口仍可发现 | decided | 保留「补充参会人 / 议程 / 我的笔记」提示 |

### 澄清完整性扫描

- 已检查的适用维度：入口与前置、正常编辑保存、空资料、未保存与失败、离开/切会/生成前刷新、窄窗、标记跳转、导出与纪要输入、隐私发送范围。
- 由证据解决的缺失事实：资料仍参与纪要和导出；保存失败现有拦截仍在；会中笔记不在会后资料条。
- 新增开放问题及处理状态：上表 4 项均已 decided。
- 明确不适用 / 不在范围的维度：数据迁移、远端授权、会中实时布局、开始卡字段。
- 非阻塞默认：关闭弹窗时按现有离开规则保存；保存失败则弹窗保持打开并保留输入。弹窗尺寸与主题复用现有会议对话框，不另开产品分叉。
- 结论：无实质阻塞项

### 风险定级与闸门建议

- 建议车道/风险：Standard / medium
- 命中的风险特征：跨多个 UI 文件与测试；会后阅读主路径的可见布局变化；草稿保存与离开拦截必须保持。
- 未命中的高风险特征：不改鉴权、支付、权限；不改笔记外发与导出隐私规则；不改存储 schema；不改公共 API；不删除会议数据。
- 不确定点：无阻塞产品未决项。实现细节（弹窗控件复用方式）留给 Plan。
- 闸门建议：规格闸门通过后进入 delivery-plan-tasks。不降为 Quick。
- 可用验证：现有 materials / leave / export 回归；offscreen Qt 布局测试；README 行为核对。
- 缺失验证：模态弹窗与窄窗打开态的视觉断言，规格中已写外观场景，Plan 再落验证矩阵。

### Explore 交接消费

- [x] `chosen_direction` → 已写入「意图」（或用户修订后的目标）
- [x] `non_goals` → 已写入「意图」边界 / 标明 N/A 及理由
- [x] `code_anchors` → 已驱动至少一处「代码事实」/「挂载点候选」检查（路径或符号已引用）
- [x] `risk_signal` → 仅作线索；「风险定级与闸门建议」已按代码事实重算（hit / miss / uncertain）
- [x] `unknowns` → 已写入「开放问题清单」或标明非阻塞丢弃

落点摘要：意图=会后资料改摘要加模态弹窗；挂载=`_build_browse` / `show_materials` / 保存拦截；Risk=medium；开放问题=4 项已决。

### 状态源与工件位置

- 后端：OpenSpec change
- 路径：`openspec/changes/meeting-materials-editor/`
<!-- delivery:gate-record:start -->
- 规格闸门：已批准 | user | 2026-12-20T14:09:31Z | sha256:5d7afdf1550f8b3e19dbfdae1010c4599d2a50bb04ffa3bccdc46f7a3d673618 | 接受警告：无 | 备注：无
- 实现闸门：已批准 | user | 2026-12-20T14:18:03Z | sha256:9d1e4e548b05e178ca16ceb6a8caa33cd1d2b09e3a7b739bb0fe4d609e7c4446 | 接受警告：W1 | 备注：用户选择开始实施
<!-- delivery:gate-record:end -->
