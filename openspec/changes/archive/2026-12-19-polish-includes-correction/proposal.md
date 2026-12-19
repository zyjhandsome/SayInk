# Proposal

## Why

当前「启用文字润色」打开且处理方式为「润色」时，模型主要去口语、补标点、理顺语序，并不把同音错字和术语写法当作必做纠错。用户需要：配好模型且开启润色时同时润色和纠错；未开启润色或未配置模型时，既不润色也不纠错。

## What Changes

- 已配置模型且开启文字润色时，输出同时完成纠错与润色。
- 未开启文字润色，或模型未配置/配置不完整时，实时输出不调用大模型，直出识别原文。
- 仅配置模型但未开启润色时，不因“已配置”而启动纠错。
- **BREAKING**：去掉全局处理方式「纠错」档，以及按应用预设「仅纠错」。开启润色后一律润色 + 纠错。
- 已保存的 `llm.mode=correct` 升级后改为润色 + 纠错；旧纠错专用提示词不再生效。
- 历史页在润色关闭后，仍允许用户确认后补做；补做时同样润色 + 纠错。
- 设置说明、效果示例与相关文档改为体现「润色自带纠错」。

## Capabilities

### New Capabilities

- `dictation-text-polish`: 日常转写在模型配置与文字润色开关约束下的润色、纠错启动条件与输出结果。

### Modified Capabilities

- `history-content-organization`: 历史页按需处理改为与实时输出相同的润色 + 纠错；润色关闭时仍允许确认后补做。

## Impact

- 实时输出：`sayink/output_pipeline.py`、`sayink/text_polisher.py`、`sayink/asr_correction.py`
- 设置与预览：`sayink/ui/settings_pages/polish.py`、`sayink/ui/settings_components.py`
- 历史补做：`sayink/ui/history_window.py`
- 文档与测试：`README.md`、`docs/shared-recognition.md`、润色/纠错相关测试

---

# 润色同时纠错：需求与代码事实简报

## 意图

### 目标与成功标准

- 目标：已配置模型且开启文字润色时，同时纠错和润色；未开启润色或未配置模型时，不润色也不纠错。
- 可观察的成功结果：
  - 模型配齐且「启用文字润色」打开：识别结果会修正有把握的同音/近音错字和术语写法，并去口语、补标点、理顺语序。
  - 设置里不再提供全局「纠错」档，也不再提供按应用「仅纠错」。
  - 「启用文字润色」关闭：实时输出为识别原文，不调用大模型。
  - 模型未配置或配置不完整：即使打开润色，也直出原文。
  - 仅配置模型、未开启润色：不启动纠错。
  - 历史页在润色关闭后，确认后仍可补做，补做结果同样是润色 + 纠错。
  - 旧配置若保存为「纠错」，升级后按润色 + 纠错处理。

### 边界与非目标

- 本次范围：日常转写实时输出；设置页润色说明与处理方式；历史按需补做；旧「纠错」配置与「仅纠错」预设的升级。
- 非目标：关闭润色后仍单独跑大模型纠错；未配置模型时做大模型纠错；会议纪要/原文精整；本地「词=误写」替换规则本身；保留「只纠错不润色」模式。
- 禁止修改路径：不改 ASR 引擎、不改 API Key 存储、不把会议纪要改成依赖文字润色开关。

## 代码事实

### 现状摘要

- 「启用文字润色」对应 `llm.enabled`，默认关闭。关闭时 `OutputPipeline.deliver_recognized_text` 直接 `_dispatch_output`，不调用大模型。
- 大模型调用还要求 `polish_settings_complete(api_url, api_key, model_name)`。配置不完整时记录警告并直出原文。
- 「处理方式」`llm.mode` 为 `polish` 或 `correct`，默认 `polish`。二者互斥：润色走 `POLISH_PROMPT`，纠错走 `CORRECTION_PROMPT`。
- `POLISH_PROMPT` 只要求去赘词、补标点、理顺语序，没有把同音错字列为必做任务。润色用户消息会附带术语表，但一般同音错字不在润色任务里。
- 纠错模式温度 0，附带术语表和上一句结尾；回包除数字/否定/英文专名外，还限制长度和改动比例。
- 识别结束后、大模型之前，会做本地 `apply_glossary_variants`，不依赖润色开关。
- 会议逐句处理还受 `meeting.polish_segments` 约束，默认关闭。
- 历史页在 `llm.enabled` 为假时，确认「仍然发送」后仍可按当前处理方式补做。

### 可复用 / 需扩展 / 冲突

#### 可直接复用

- 现有 LLM 传输、远程确认、失败回退原文、润色保真检查。
- 纠错提示中的同音错字、术语写法、没把握不改等约束。
- 本地误写替换。

#### 需要扩展

- 润色内置提示词与设置说明，使处理方式为润色时明确包含纠错。
- 润色请求可补上纠错已有的上一句上文，减少跨句错字。
- 效果示例、README、历史按钮语义与测试。

#### 需求与现状冲突

- 现状把润色和纠错做成互斥处理方式；已确认去掉「纠错」档，开着润色时一律润色+纠错。
- 历史页允许在润色关闭后确认补做；已确认保留这一例外，实时输出仍遵守关闭即直出。

### 挂载点候选

| 优先级 | 路径/符号 | 理由 |
|---|---|---|
| 必选 | `sayink/text_polisher.py` `POLISH_PROMPT` / `build_system_prompt` | 润色任务定义 |
| 必选 | `sayink/output_pipeline.py` `deliver_recognized_text` | 实时启动条件已在此汇合 |
| 必选 | `sayink/ui/settings_pages/polish.py` `LLM_MODE_HINT` | 用户可见的处理方式说明 |
| 备选 | `sayink/asr_correction.py` `correction_user_prompt` | 润色若复用上文/术语表格式 |
| 备选 | `sayink/ui/history_window.py` `_polish_selected_session` | 历史与实时处理方式对齐 |

### 波及线索

- 调用方：实时输出、历史按需润色、按应用预设、会议在 `polish_segments` 打开时的逐句处理。
- 测试：`tests/test_text_polisher.py`、`tests/test_asr_correction.py`、`tests/test_history_window.py`、`tests/test_settings_general.py`、`tests/test_readme_features.py`。
- 文档：`README.md` 输出与润色、`docs/shared-recognition.md`。
- 自定义润色提示词会整段替换内置提示词；内置提示词原文粘贴仍视为未自定义。

### 质量画像与验收

| profile | required / not_required | 证据与验收 |
|---|---|---|
| functional | required | 上表四种配置/开关组合的输出行为；润色结果包含纠错任务；失败回退原文 |
| visual | required | 设置页将去掉「处理方式」下拉和「仅纠错」预设，并改润色说明与预览。无既有截图基线，采用 `spec_assertion`，基线 `n/a`：开启润色后说明须写明同时纠错和润色；预览须同时体现改错字与整理文句；界面不再出现「纠错」处理方式或「仅纠错」预设 |
| accessibility | required | 去掉处理方式下拉后，剩余润色开关、提示词和应用预设仍须可键盘到达，且 accessible name 仍能区分各项 |
| performance | not_required | 仍为一次大模型往返，不新增第二次调用 |
| compatibility | required | 旧 `llm.mode=correct` 升级为润色+纠错；旧纠错提示词不再生效；「仅纠错」预设移除；「直出原文」保持不变 |

### 证据表

| 类型 | 结论 | 证据 |
|---|---|---|
| 事实 | 润色关闭时实时输出不调用大模型 | `sayink/output_pipeline.py` `deliver_recognized_text` |
| 事实 | 润色与纠错是互斥 `llm.mode` | `sayink/text_polisher.py` `LLM_MODES`、`build_system_prompt` |
| 事实 | 内置润色提示词未要求改同音错字 | `POLISH_PROMPT` |
| 事实 | 纠错提示词只改错字、不润色 | `sayink/asr_correction.py` `CORRECTION_PROMPT` |
| 事实 | 模型未配齐时即使开启润色也直出原文 | `polish_settings_complete` 与 `deliver_recognized_text` |
| 事实 | 本地误写替换不依赖润色开关 | `sayink/app.py` `_on_final_result` → `apply_glossary_variants` |
| 事实 | 历史页在润色关闭后可确认补做 | `confirm_polish_while_disabled` |
| 事实 | 会议逐句处理默认关闭 | `meeting.polish_segments` 默认 `False` |
| 推断 | 一次润色提示词同时要求纠错，即可满足「开着润色时润色+纠错」，无需第二次往返 | 现有 `PolishWorker` 单次请求 |
| 决策 | 去掉「纠错」档；历史关闭后仍可确认补做 | 开放问题清单 Q1、Q2 |
| 决策 | 应用预设「仅纠错」与旧 `correct` 配置 | 开放问题清单 Q4、Q5 |

## 消歧与闸门

### 开放问题清单

| 优先级 | 问题 | 代码事实背景 | 选项与影响（摘要） | 建议 | 状态 | 最终决策 |
|---|---|---|---|---|---|---|
| 必选 | Q1 处理方式仍选「纠错」时做什么 | 当前「纠错」只改错字、保留口语 | A 保持只纠错；B 也改成润色+纠错；C 去掉「纠错」档 | A | decided | 用户 / 2026-12-19：C，去掉「纠错」档，开着润色就一律润色 + 纠错 |
| 必选 | Q2 润色关闭时，历史页能否确认后补做 | 当前可「仍然发送」 | A 保持确认后可补做；B 关闭后历史也不能润色/纠错 | A | decided | 用户 / 2026-12-19：A，历史页保持确认后可补做 |
| 非阻塞 | Q3 会议在 `polish_segments` 打开时是否同样润色+纠错 | 会议逐句处理复用同一后处理开关 | 跟随实时规则 | 跟随：避免会议与日常两套润色语义 | deferred | 非阻塞默认：跟随 |
| 必选 | Q4 按应用预设「仅纠错」是否保留 | 去掉全局「纠错」档后，应用仍可绑定 `correct` | A 保留；B 一并去掉 | A | decided | 用户 / 2026-12-19：B，一并去掉，这些应用改为润色 + 纠错 |
| 必选 | Q5 已保存为「纠错」的旧配置如何升级 | `llm.mode=correct` 与 `llm.prompt_correct` 可能已存在 | A 升为润色+纠错；B 旧配置继续只纠错 | A | decided | 用户 / 2026-12-19：A，升级后改为润色 + 纠错，旧纠错提示词不再生效 |

### 澄清完整性扫描

- 已检查的适用维度：启动条件、关闭/未配置失败路径、历史调用方、会议开关、自定义提示词、应用预设、设置文案。
- 由证据解决的缺失事实：实时关闭与未配置已直出原文；本地误写替换独立于大模型。
- 新增开放问题及处理状态：Q1、Q2、Q4、Q5 已决；Q3 非阻塞默认跟随。
- 明确不适用 / 不在范围的维度：支付、账号权限、数据 schema 迁移、会议纪要生成。配置字段升级属于兼容处理，已由 Q5 决定。
- 结论：无实质阻塞项

### 风险定级与闸门建议

- 建议车道/风险：High / `high`
- 命中的风险特征：核心业务链路（识别后的实时出字与粘贴）；润色开启时会把口述文本发到已配置模型（既有隐私面，本次扩大润色任务范围）。
- 未命中的高风险特征：不改鉴权、支付、权限模型、数据 schema、公共 API 协议；关闭润色后不新增外发。
- 不确定点：用户自定义润色提示词仍会整段替换内置提示词，不会自动带上新的纠错指令。
- 闸门建议：先完成产品澄清，再规格批准；实现前另走实现闸门。不得按 Quick 实施。
- 可用验证：现有润色/纠错单测与 README 行为测试；可补提示词与启动条件测试。
- 缺失验证：真实模型上「润色+纠错」样例需在实施后抽测，不能只靠提示词断言。

### Explore 交接消费

N/A — 无 explore handoff

### 状态源与工件位置

- 后端：OpenSpec change
- 路径：`openspec/changes/polish-includes-correction/`
<!-- delivery:gate-record:start -->
- 规格闸门：已批准 | user | 2026-12-19T06:49:54Z | sha256:5221791bb97ec3847e5aab0096d35ae3fa8fee130d807f61e9a496fcc1960026 | 接受警告：无 | 备注：无
- 实现闸门：已批准 | user | 2026-12-19T07:16:03Z | sha256:6f6e8446ca09a4302bbf2d30caa36d906339c9475983f38a62fb3d803aa8e048 | 接受警告：W1 | 备注：High: combined polish+correction on live output path
<!-- delivery:gate-record:end -->
