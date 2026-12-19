# Visual evidence

assessment_mode: spec_assertion
baseline: n/a

## V1 润色开启

- route: AI 服务 / 文字润色
- state: 润色开启
- assertion: 设置页不再出现「处理方式」下拉和「纠错」选项；启用说明写明同时纠错和润色；预览同时体现改错字与整理文句。
- evidence: `tests/test_settings_general.py::TestMeetingSettings::test_polish_settings_no_longer_offer_correction_only_mode`
- result: pass

## V2 应用预设列表

- route: AI 服务 / 文字润色
- state: 应用预设列表
- assertion: 预设列表不再提供「仅纠错」。
- evidence: `tests/test_text_polisher.py::TestPolishPrompt::test_correction_only_app_preset_is_no_longer_offered` 与设置页 `APP_STYLE_PRESETS` 填充
- result: pass

final_visual_result: pass
