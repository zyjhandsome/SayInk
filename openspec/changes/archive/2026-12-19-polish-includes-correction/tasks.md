# 润色同时纠错：实施任务清单

## 执行规则

- 权威状态源：`openspec/changes/polish-includes-correction/`
- 风险/闸门：High；规格已批准；实施前需实现闸门
- 禁止范围：不改 ASR 引擎、API Key 存储、会议纪要/原文精整、本地误写替换规则；不恢复只纠错模式
- 必须执行的最终验证：见最终验证表

## 任务

- [x] 任务 1：合并润色提示词，使一次后处理同时纠错和润色
  - 对应需求/场景：Polish and correction run together only when enabled and configured / 开启润色且模型已配置时同时纠错和润色
  - 前置依赖：无
  - 目标文件/符号：`sayink/text_polisher.py` `POLISH_PROMPT` `build_system_prompt` `polish_user_prompt`；`tests/test_text_polisher.py`
  - 允许修改：内置润色提示词、润色用户消息、对应单测
  - 禁止修改：本地误写替换、会议纪要提示词
  - 实施步骤：先写失败测试，断言内置润色提示词要求修正同音/近音错字和术语写法，同时保留去赘词与补标点；再改 `POLISH_PROMPT`；润色用户消息继续附带术语表，并带上近期上下文
  - 失败测试或已批准替代验证：先让 `test_prompt_contains_rules` 或新增用例在旧提示词上失败
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_text_polisher.py tests/test_asr_correction.py -q`
  - 预期结果：exit 0；内置润色提示词同时包含纠错与润色约束
  - 质量层/证据：functional
  - 迁移/回滚：恢复旧 `POLISH_PROMPT`
  - 完成定义：新提示词测试通过，自定义提示词仍整段替换内置提示词
  - 负责人/冲突说明：与任务 2 共享 `text_polisher.py`，须先完成本任务

- [x] 任务 2：实时输出在开启且配齐时走合并后处理，关闭或未配置时直出原文
  - 对应需求/场景：Polish and correction run together only when enabled and configured / 开启润色且模型已配置时同时纠错和润色；Live output skips model processing when polish is off or unconfigured / 未开启润色时直出原文；Live output skips model processing when polish is off or unconfigured / 未配置模型时直出原文
  - 前置依赖：任务 1
  - 目标文件/符号：`sayink/output_pipeline.py` `deliver_recognized_text` `on_polish_complete`；`tests/test_readme_features.py`
  - 允许修改：实时后处理路由、回包检查改为润色保真检查、相关行为测试
  - 禁止修改：粘贴与剪贴板恢复逻辑
  - 实施步骤：先补失败测试，覆盖开启且配齐、关闭、未配置三种路径；再让实时路径不再按 `llm.mode=correct` 走只纠错；回包统一用润色保真检查
  - 失败测试或已批准替代验证：旧代码在「开启润色时期望纠错约束」或「不再出现纠错动作名」上失败
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_readme_features.py tests/test_polish_fidelity.py -q`
  - 预期结果：exit 0；关闭或未配置时不调用模型；开启且配齐时调用合并后处理
  - 质量层/证据：functional
  - 迁移/回滚：恢复按 `llm.mode` 分流
  - 完成定义：三种启动条件测试通过
  - 负责人/冲突说明：依赖任务 1 的提示词

- [x] 任务 3：设置页去掉全局纠错档，并更新说明与预览
  - 对应需求/场景：Polish and correction run together only when enabled and configured / 设置中不再提供全局纠错档
  - 前置依赖：任务 1
  - 目标文件/符号：`sayink/ui/settings_pages/polish.py` `LLM_MODE_HINT` `llm_mode_combo`；`sayink/ui/settings_components.py` `POLISH_PREVIEW_SAMPLES`；`tests/test_settings_general.py`
  - 允许修改：文字润色设置页、预览示例、设置测试
  - 禁止修改：接口配置与会议纪要设置的字段语义
  - 实施步骤：先改测试，断言设置页不再出现处理方式「纠错」，说明写明同时纠错和润色；再移除下拉，保留润色开关、提示词和应用预设；更新预览示例，使其同时体现改错字和整理文句
  - 失败测试或已批准替代验证：旧 UI 仍能找到 `llm_mode_combo` 的「纠错」项时测试失败
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_settings_general.py tests/test_settings_typed_pages.py -q`
  - 预期结果：exit 0；设置页无全局纠错档；剩余控件 accessible name 仍可区分
  - 质量层/证据：visual V1；accessibility
  - 迁移/回滚：恢复处理方式下拉
  - 完成定义：设置测试通过，并记录 V1 文案/控件断言
  - 负责人/冲突说明：与任务 4 都改设置页，须在任务 4 之前完成下拉移除

- [x] 任务 4：升级旧纠错配置，并去掉仅纠错应用预设
  - 对应需求/场景：Legacy correction settings migrate to combined polish / 旧的纠错模式升级为润色加纠错；Legacy correction settings migrate to combined polish / 仅纠错应用预设不再生效
  - 前置依赖：任务 2、任务 3
  - 目标文件/符号：`sayink/config.py` `Config.get`；`sayink/text_polisher.py` `APP_STYLE_PRESETS` `parse_app_presets_editor`；`sayink/output_pipeline.py` `_resolve_target_polish_plan`；`tests/test_config.py`
  - 允许修改：模式读取归一、预设表、旧预设忽略、配置与预设测试
  - 禁止修改：凭据管理器与 API Key 读写
  - 实施步骤：先写失败测试：`llm.mode=correct` 读出后按润色处理；预设列表不再含「仅纠错」；已存 `preset=correct` 不再切换到只纠错。再改配置读取、预设表和实时预设解析。「直出原文」保持不变
  - 失败测试或已批准替代验证：旧 `normalize_llm_mode("correct")` 仍返回 correct 时测试失败
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_config.py tests/test_text_polisher.py tests/test_readme_features.py -q`
  - 预期结果：exit 0；旧纠错模式和仅纠错预设都不再产生只纠错行为
  - 质量层/证据：compatibility；visual V2
  - 迁移/回滚：恢复 `correct` 为合法模式和预设
  - 完成定义：升级测试通过，「直出原文」仍跳过模型
  - 负责人/冲突说明：依赖任务 2 的实时路由和任务 3 的设置页

- [x] 任务 5：历史页按需处理改为润色加纠错，并保留关闭后的确认补做
  - 对应需求/场景：On-demand AI polishing for a single history session / 单条历史补润色成功；On-demand AI polishing for a single history session / 结果未通过保真检查；On-demand AI polishing for a single history session / LLM 未配置或润色请求失败；On-demand AI polishing for a single history session / 润色关闭时确认后仍可补做
  - 前置依赖：任务 1、任务 4
  - 目标文件/符号：`sayink/ui/history_window.py` `_polish_selected_session` `_llm_action_label` `confirm_polish_while_disabled`；`tests/test_history_window.py`
  - 允许修改：历史按需处理、按钮文案、历史测试
  - 禁止修改：历史合并、删除、转为会议
  - 实施步骤：先改测试，按钮不再因纠错模式显示「纠错」，关闭润色后确认仍可补做，补做走合并提示词和润色保真检查；再改历史窗口调用
  - 失败测试或已批准替代验证：旧测试若仍期望纠错模式按钮文案则先改为失败的新断言
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_history_window.py tests/test_diagnostics_and_history_polish.py -q`
  - 预期结果：exit 0；历史补做与实时合并行为一致；关闭后取消确认不发送
  - 质量层/证据：functional
  - 迁移/回滚：恢复按模式切换按钮文案
  - 完成定义：历史相关场景测试通过
  - 负责人/冲突说明：依赖合并提示词和配置升级

- [x] 任务 6：更新产品文档并跑回归
  - 对应需求/场景：Polish and correction run together only when enabled and configured / 开启润色且模型已配置时同时纠错和润色；Legacy correction settings migrate to combined polish / 旧的纠错模式升级为润色加纠错
  - 前置依赖：任务 1–5
  - 目标文件/符号：`README.md`；`docs/shared-recognition.md`；`tests/test_readme_features.py`
  - 允许修改：润色/纠错相关说明与文档一致性测试
  - 禁止修改：与本次无关的 README 章节
  - 实施步骤：把 README 与公共识别说明改成「开启润色即润色+纠错；关闭或未配置则直出原文」；写明自定义提示词不会自动带上纠错指令；跑文档一致性测试和本 change 相关回归
  - 失败测试或已批准替代验证：README 仍写处理方式分为润色/纠错时，文档测试失败
  - 验证命令/动作：`C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_readme_features.py tests/test_text_polisher.py tests/test_asr_correction.py tests/test_settings_general.py tests/test_history_window.py tests/test_config.py -q`
  - 预期结果：exit 0
  - 质量层/证据：functional；compatibility
  - 迁移/回滚：恢复文档旧表述
  - 完成定义：文档与回归通过
  - 负责人/冲突说明：必须在功能任务之后

## 集成顺序

任务 1 → 任务 2 → 任务 3 → 任务 4 → 任务 5 → 任务 6。不可并行。

## 最终验证

| 命令/动作 | 覆盖范围 | 预期结果 |
|---|---|---|
| `C:\Users\zyjhandsome\AppData\Local\Programs\Python\Python310\python.exe -m pytest tests/test_text_polisher.py tests/test_asr_correction.py tests/test_readme_features.py tests/test_polish_fidelity.py tests/test_settings_general.py tests/test_settings_typed_pages.py tests/test_config.py tests/test_history_window.py tests/test_diagnostics_and_history_polish.py -q` | 提示词、实时路由、设置、配置升级、历史补做 | exit 0 |
| 打开 AI 服务文字润色页，核对说明、预览、预设列表 | V1、V2 | 无「纠错」处理方式，无「仅纠错」预设，说明写明同时纠错和润色 |
| `openspec validate "polish-includes-correction" --type change --json` | 工件结构 | `valid: true` |
