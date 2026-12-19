# dictation-text-polish Specification

## Purpose

规定日常转写在模型已配置且文字润色开启时，必须同时纠错和润色；在润色关闭或模型未配置时，不得调用大模型做润色或纠错。

## Requirements

### Requirement: Polish and correction run together only when enabled and configured

The system MUST run a single post-recognition pass that both corrects recognition errors and polishes wording when text polish is enabled and the AI model settings are complete. The system MUST NOT offer a separate global correction-only mode.

#### Scenario: 开启润色且模型已配置时同时纠错和润色
- **GIVEN** 文字润色已开启，接口、密钥和模型名已配齐，远程地址已确认
- **WHEN** 单次或持续转写得到一句含同音错字和口语赘词的识别结果
- **THEN** 系统把该句发给已配置模型做一次后处理
- **AND** 被接受的结果同时修正有把握的错字或术语写法，并去掉口语赘词、补全标点或理顺语序

#### Scenario: 设置中不再提供全局纠错档
- **WHEN** 用户打开 AI 服务中的文字润色设置
- **THEN** 界面不再提供「处理方式」里的「纠错」选项
- **AND** 润色说明写明开启后会同时纠错和润色

### Requirement: Live output skips model processing when polish is off or unconfigured

The system MUST output the recognized text without calling the language model for polish or correction when text polish is disabled, or when model settings are incomplete. Configuring a model MUST NOT by itself start correction.

#### Scenario: 未开启润色时直出原文
- **GIVEN** 文字润色关闭，即使模型已经配置
- **WHEN** 单次或持续转写完成识别
- **THEN** 系统不调用大模型
- **AND** 实时输出为识别原文，本地术语误写替换仍可生效

#### Scenario: 未配置模型时直出原文
- **GIVEN** 文字润色已开启，但接口、密钥或模型名不完整
- **WHEN** 转写完成识别
- **THEN** 系统不调用大模型，实时输出为识别原文

### Requirement: Legacy correction settings migrate to combined polish

On upgrade, the system MUST treat a previously saved correction-only processing mode as combined polish and correction. The system MUST ignore a previously saved correction-only custom prompt for live dictation. Per-app correction-only presets MUST no longer be available; those apps MUST follow the combined polish behavior unless bound to raw output.

#### Scenario: 旧的纠错模式升级为润色加纠错
- **GIVEN** 旧配置的处理方式为纠错，且文字润色已开启、模型已配置
- **WHEN** 用户升级后完成一句转写
- **THEN** 系统按润色 + 纠错处理该句，不再只纠错

#### Scenario: 仅纠错应用预设不再生效
- **GIVEN** 旧配置把某应用绑定为「仅纠错」
- **WHEN** 用户升级后向该应用听写，且文字润色已开启、模型已配置
- **THEN** 该应用得到润色 + 纠错结果，而不是只纠错
- **AND** 设置中不再提供「仅纠错」预设；「直出原文」绑定保持不变
