# history-content-organization Specification

## Purpose

定义转写历史窗口的单会话就地编辑（按当前查看的润色或原文视图分别保存）、单会话按需补润色/纠错、多会话合并（8 秒可撤销）以及转为会议记录的交互与持久化行为。

## Requirements
### Requirement: Single-session inline editing updates active view cleanly

The history window SHALL allow users to edit the text of a single selected dictation session: saving in the polished view persists into `polished_text` without modifying `raw_text`, while saving in the raw view updates `raw_text` directly (locking the view switcher while editing).

#### Scenario: 用户编辑单条历史会话并保存
- **WHEN** 用户在历史页选中单条会话，点击「编辑」修改文本并点击「保存」
- **THEN** 系统将修改后的文本通过 `HistoryStore` 写入该会话分段的 `polished_text`
- **AND** 该会话的 `raw_text` 保持原始识别内容不变，「润色 | 原文」切换条可见且可随时切回「原文」对照

#### Scenario: 用户取消单条历史编辑
- **WHEN** 用户在编辑态点击「取消」或切换到其他会话而不保存
- **THEN** 数据库中的 `polished_text` 与 `raw_text` 均不被修改，详情区恢复只读展示

### Requirement: On-demand AI polishing for a single history session

The history window SHALL allow users to trigger AI polishing (or re-polishing) on a single selected history session using the configured OpenAI-compatible LLM endpoint. The on-demand pass MUST use the same combined correction and polish behavior as live dictation.

#### Scenario: 单条历史补润色成功
- **WHEN** 已配置完整的 LLM 服务，用户在单条历史详情点击「润色」（已有润色时为「重新润色」）
- **THEN** 系统异步对该会话的原文做与实时输出相同的润色 + 纠错，使用当前润色提示词与术语表，完成后写回润色文本，自动切换到「润色」视图并显示完成反馈

#### Scenario: 结果未通过保真检查
- **WHEN** 模型返回的文本未通过与实时输出相同的保真检查（数字、否定、英文专名）
- **THEN** 不写回润色文本，底部 Toast 说明原因，原文与已有润色文本保持不变

#### Scenario: LLM 未配置或润色请求失败
- **WHEN** 用户点击「润色」但 LLM 配置不完整，或请求超时/报错
- **THEN** 未配置时引导用户打开「AI 服务」设置页；请求失败时在底部 Toast 提示失败原因，且绝不覆盖或清空已有的原文与润色文本

#### Scenario: 润色关闭时确认后仍可补做
- **WHEN** 文字润色关闭，但 LLM 服务已配置，用户在历史详情点击「润色」并确认仍然发送
- **THEN** 系统对该条原文做润色 + 纠错并写回润色文本
- **AND** 用户取消确认时，不发送原文，也不改写已有文本

### Requirement: Batch merge of multiple history sessions with undo

The history window SHALL allow users to merge two or more selected dictation sessions into a single chronological session with an 8-second undo window.

#### Scenario: 多选会话合并并在超时后落库
- **WHEN** 用户在历史页选中 ≥2 条会话并点击「合并」
- **THEN** 列表立即预览合并后的单条会话（以最早会话的 `session_id` 为主会话，所有分段按时间从早到晚重排连续 `seq`），底部弹出 8 秒「撤销」Toast；8 秒到期后通过 `HistoryStore` 持久化合并

#### Scenario: 用户在 8 秒内撤销合并
- **WHEN** 用户在合并后的 8 秒窗口内点击 Toast 上的「撤销」按钮
- **THEN** 取消待提交的合并操作，各会话恢复合并前的独立状态与原始分段归属

### Requirement: Promote single or multiple history sessions to a meeting

The history window SHALL allow users to promote a single selected session or multiple selected sessions into a new ended meeting record (by copying segments) and navigate directly to that meeting in the Meeting workbench.

#### Scenario: 单条或多条历史转为会议并跳转
- **WHEN** 用户在单选态点击「转为会议」或在多选态点击「合并转为会议」
- **THEN** 系统在 `meetings` 表创建一条 `status = 'ended'` 的新会议记录，将所选历史会话的分段按时间顺序复制写入该 `meeting_id`（`trigger_mode = 'meeting'`），保留原日常转写历史不变
- **AND** 主窗口自动切换到「会议」页并选中打开该新建会议，用户可直接选模板生成纪要、重命名说话人或编辑导出
