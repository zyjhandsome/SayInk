# Design

## Context

见 `proposal.md` 的 Why / 代码事实。当前实时后处理由 `llm.enabled` 与 `polish_settings_complete` 共同决定是否调用模型；`llm.mode` 在 `polish` 与 `correct` 之间互斥。润色提示词不把同音纠错列为必做任务。历史页在润色关闭后可确认补做。

本设计深度：High 全量。原因：改动落在识别后出字主路径，并包含配置升级与设置控件移除。

## Goals / Non-Goals

**Goals:**
- 开启润色且模型配齐时，一次模型调用同时纠错和润色。
- 关闭润色或模型未配齐时，实时输出不调用模型。
- 去掉全局「纠错」档和「仅纠错」预设，并升级旧配置。
- 历史页在润色关闭后仍可确认补做，补做走同一套润色+纠错。

**Non-Goals:**
- 关闭润色后单独纠错。
- 两次模型往返（先纠错再润色）。
- 改会议纪要/原文精整，或改本地误写替换规则。

## 已批准目标与约束

- 目标：见简报「意图」。
- 非目标：见简报「边界与非目标」。
- 风险/闸门：High；规格已批准；实施前需实现闸门。

## 已刷新代码事实

| 结论 | 证据 | 新鲜度 |
|---|---|---|
| 实时启动条件在 `deliver_recognized_text` | `sayink/output_pipeline.py` | 本轮核对，分支 `main` |
| 润色/纠错提示词互斥 | `build_system_prompt`、`POLISH_PROMPT`、`CORRECTION_PROMPT` | 本轮核对 |
| 设置页有处理方式下拉 | `PolishSettingsPage._build_polish_section` | 本轮核对 |
| 应用预设含 `correct`/`仅纠错` | `APP_STYLE_PRESETS`、`_resolve_target_polish_plan` | 本轮核对 |
| `Config.get("llm.mode")` 仍接受 `correct` | `sayink/config.py` | 本轮核对 |
| 历史关闭后可确认补做 | `confirm_polish_while_disabled` | 本轮核对 |
| 无其他 active change | `openspec list --json` 仅本 change | 本轮核对 |

## 技术决策清单

| ID | 待决事项 | 决策归属 | 实质影响 | 选项与建议 | 状态 | 最终结论与记录 |
|---|---|---|---|---|---|---|
| D1 | 一次调用还是先纠错再润色 | Agent | 延迟与实现复杂度 | 一次调用 / 两次往返 | decided | 一次调用：规格只要求同时完成两件事，且性能画像要求不新增第二次往返 |
| D2 | 合并后用哪套回包检查 | Agent | 正常润色是否被误拒 | 润色保真检查 / 纠错改动比例门槛 | decided | 用润色保真检查。合并结果会删赘词、改标点，纠错的两成改动门槛会误杀 |
| D3 | 自定义润色提示词是否自动追加纠错指令 | Agent | 尊重用户自定义 | 整段替换 / 强制追加 | decided | 保持整段替换；与现状一致。不确定点已写入简报 |
| D4 | 旧 `llm.mode=correct` 如何读 | 用户已决 Q5 | 升级行为 | 读成润色+纠错 | decided | `Config.get("llm.mode")` 将 `correct` 归一为 `polish`；`prompt_correct` 不再生效 |
| D5 | 「仅纠错」预设 | 用户已决 Q4 | 应用级行为 | 去掉并跟随润色+纠错 | decided | 从 `APP_STYLE_PRESETS` 移除；已存 `preset=correct` 视为无特殊预设 |

无剩余用户必决技术事项。

## 方案比较

### 方案 A：一次提示词同时纠错和润色

- 方案形态：扩展 `POLISH_PROMPT`，要求先修正有把握的同音/近音错字和术语写法，再去赘词、补标点、理顺语序。实时与历史都走这一次调用。
- 收益：延迟与现在润色相同；符合「开着润色就润色+纠错」。
- 成本/风险：模型可能借纠错改义；继续用现有数字/否定/英文专名检查，失败回退原文。
- 可逆性：可恢复旧提示词与处理方式下拉。
- 验证方式：提示词断言、启动条件测试、设置/历史 UI 测试。

### 方案 B：先纠错再润色两次调用

- 方案形态：先走现有纠错门槛，再润色。
- 收益：纠错阶段约束更严。
- 成本/风险：每句多一次往返，持续转写更容易积压。
- 可逆性：可回退，但超时与排队逻辑更复杂。
- 验证方式：需新增串行失败与超时用例。

## 最终决策

- 选定方案：A
- 选择理由：满足已批准行为，且不增加往返。
- 未选方案及原因：B 增加延迟，超出本次性能约束。
- 决策来源 / 批准记录：规格闸门已批准；D1–D3 为 Agent 决定。

## 集成方式与数据流/控制流

1. 识别完成 → 本地大小写还原与误写替换（不变）。
2. `deliver_recognized_text`：若润色关闭、模型未配齐、远程未确认、或应用绑定「直出原文」→ 直出原文。
3. 否则一次调用合并后的润色提示词；用户消息带术语表，并带上现有近期上下文。
4. 回包走润色保真检查；失败回退原文。
5. 历史按需处理走同一提示词与检查；润色关闭时仍先确认。

## 接口与状态模型

- `llm.enabled`：实时是否调用模型的总开关，语义不变。
- `llm.mode`：读取时一律视为 `polish`；写入不再提供 `correct`。
- `llm.prompt`：润色提示词；`llm.prompt_correct` 保留字段但不参与实时/历史后处理。
- `llm.app_presets`：不再接受 `correct`；加载时丢弃或忽略该预设。
- UI：去掉处理方式下拉；润色说明改为同时纠错和润色；预览只保留合并后的示例。

## 失败处理与可观测性

- 模型失败、超时、空结果、保真失败：回退原文，行为与现在润色失败相同。
- 日志继续记录后处理失败原因；动作名称统一为润色。
- 不新增遥测。

## 兼容、迁移与回滚

- 启动时把已存 `llm.mode=correct` 视为润色；应用预设中的 `correct` 忽略。
- 「直出原文」预设不变。
- 回滚：恢复处理方式下拉、旧提示词和 `correct` 模式即可；配置字段可保留。

## 安全与性能

- 关闭润色后实时路径仍不外发文本。历史确认补做保持现有警告。
- 远程确认规则不变。
- 仍一次往返；温度保持现有润色 `0.3`，不改为纠错的 `0`，以免书面整理变僵。

## 验证策略

### 质量画像

| profile | requirement/acceptance | task | validation |
|---|---|---|---|
| functional | 开启且配齐 → 润色+纠错；关闭或未配置 → 直出原文 | 任务 1–4 | pytest 对应文件 |
| visual | 设置页不再出现纠错档/仅纠错；说明与预览体现合并行为 | 任务 3、5 | 设置页控件与文案断言 |
| accessibility | 去掉下拉后剩余控件仍可到达且名称可区分 | 任务 3 | 设置页 accessibleName 断言 |
| compatibility | 旧 correct 模式与仅纠错预设升级 | 任务 4 | 配置与预设解析测试 |

### Visual validation matrix

| ID | baseline/substitute | route | state | browser/viewport | diff policy | evidence path | required_for_verified | failure proves |
|---|---|---|---|---|---|---|---|---|
| V1 | n/a（spec_assertion） | AI 服务 / 文字润色 | 润色开启 | desktop settings window | 文案与控件存在性，不比像素 | `openspec/changes/polish-includes-correction/visual-evidence.md` | yes | 仍显示「纠错」处理方式或说明未写同时纠错 |
| V2 | n/a（spec_assertion） | AI 服务 / 文字润色 | 应用预设列表 | desktop settings window | 预设选项存在性 | `openspec/changes/polish-includes-correction/visual-evidence.md` | yes | 仍提供「仅纠错」 |

## 需求追溯

| 需求/场景 | 设计要素 | 任务 | 验证 |
|---|---|---|---|
| Polish and correction run together only when enabled and configured / 开启润色且模型已配置时同时纠错和润色 | 方案 A，合并提示词 | 任务 1、2 | `tests/test_text_polisher.py`、`tests/test_readme_features.py` |
| Polish and correction run together only when enabled and configured / 设置中不再提供全局纠错档 | 去掉下拉 | 任务 3 | `tests/test_settings_general.py` |
| Live output skips model processing when polish is off or unconfigured / 未开启润色时直出原文 | 保持 `llm.enabled` 总开关 | 任务 2 | `tests/test_readme_features.py` |
| Live output skips model processing when polish is off or unconfigured / 未配置模型时直出原文 | 保持 `polish_settings_complete` | 任务 2 | `tests/test_readme_features.py` |
| Legacy correction settings migrate to combined polish / 旧的纠错模式升级为润色加纠错 | D4 | 任务 4 | `tests/test_config.py` |
| Legacy correction settings migrate to combined polish / 仅纠错应用预设不再生效 | D5 | 任务 4 | `tests/test_text_polisher.py` |
| On-demand AI polishing for a single history session / 单条历史补润色成功 | 历史走合并提示词 | 任务 5 | `tests/test_history_window.py` |
| On-demand AI polishing for a single history session / 结果未通过保真检查 | 润色保真检查 | 任务 5 | `tests/test_history_window.py` |
| On-demand AI polishing for a single history session / LLM 未配置或润色请求失败 | 保持失败提示 | 任务 5 | `tests/test_history_window.py` |
| On-demand AI polishing for a single history session / 润色关闭时确认后仍可补做 | Q2 | 任务 5 | `tests/test_history_window.py` |

## 已知风险与非目标

- 自定义提示词不会自动获得纠错指令。
- 真实模型纠错质量不能只靠提示词断言，实施后需抽测。
- 不恢复「只纠错不润色」。

## 实现就绪审查

### 结论

- 就绪
- 风险等级：high
- 所需批准：实现闸门

### 阻塞项

- 无

### 警告项

- W1：自定义润色提示词不会自动带上新的纠错指令 → 实施时保持整段替换，并在 README 写明；实现闸门需明示接受。

### 建议项

- 实施后用一条含同音错字和口语赘词的样例做一次真实模型抽测。

### 覆盖情况

| 需求/场景 | 技术计划 | 任务 | 验证 | 状态 |
|---|---|---|---|---|
| 开启润色且模型已配置时同时纠错和润色 | 方案 A | 任务 1、2 | 提示词与实时路由测试 | 覆盖 |
| 设置中不再提供全局纠错档 | 去掉下拉 | 任务 3 | 设置页测试 | 覆盖 |
| 未开启润色时直出原文 | 保持总开关 | 任务 2 | README 行为测试 | 覆盖 |
| 未配置模型时直出原文 | 保持完整性检查 | 任务 2 | README 行为测试 | 覆盖 |
| 旧的纠错模式升级为润色加纠错 | D4 | 任务 4 | 配置测试 | 覆盖 |
| 仅纠错应用预设不再生效 | D5 | 任务 4 | 预设解析测试 | 覆盖 |
| 单条历史补润色成功 | 历史走合并提示词 | 任务 5 | 历史窗口测试 | 覆盖 |
| 结果未通过保真检查 | 润色保真检查 | 任务 5 | 历史窗口测试 | 覆盖 |
| LLM 未配置或润色请求失败 | 保持失败提示 | 任务 5 | 历史窗口测试 | 覆盖 |
| 润色关闭时确认后仍可补做 | Q2 | 任务 5 | 历史窗口测试 | 覆盖 |

### 技术决策就绪度

- 对齐完整性扫描：已检查迁移、失败回退、历史例外、自定义提示词、应用预设；无剩余阻塞。
- Agent 自主决定及依据：D1–D3。
- 用户决定及记录：Q1、Q2、Q4、Q5。
- 回 Frame 的事项及状态：无。
- 剩余待决阻塞项：无

### 代码事实新鲜度

- 分支/提交：`main`，工作区仅本 change 未跟踪文件。
- 变基/重构检查：规划期间目标文件未改名。
- 缺失/改名路径：无

### 并行安全

- 独立任务组：无。任务共享提示词、配置和设置页，必须串行。
- 共享文件/状态：`text_polisher.py`、`config.py`、`output_pipeline.py`、设置页、历史页。
- 所有权：单会话顺序实施。
- 集成顺序：任务 1 → 2 → 3 → 4 → 5 → 6。
- **其他 active changes 路径重叠（G8）：** 无

### 后端结构验证

- 命令/工具：`openspec validate "polish-includes-correction" --type change --json`；`validate_delivery_change.mjs`
- 结果：`valid: true`；`PASS: delivery change checks passed`

### 闸门记录

见 `proposal.md`「状态源与工件位置」的闸门记录块。规格闸门已批准；实现闸门待批准。

### High 内部五面自检

- design：已写方案比较、数据流、失败与迁移。
- tasks：见 `tasks.md` 纵向切片。
- rollback：恢复提示词、下拉和 correct 模式。
- security：关闭润色后实时不外发；历史确认保留。
- validation：每条场景有测试命令；视觉用 spec_assertion。
