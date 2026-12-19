# Spec Delta

## MODIFIED Requirements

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
