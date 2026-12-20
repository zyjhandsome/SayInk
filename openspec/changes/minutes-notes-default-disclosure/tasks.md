# 远端纪要默认发送我的笔记：实施任务清单

## 执行规则

- 权威状态源：`openspec/changes/minutes-notes-default-disclosure/`
- 风险/闸门：High；用户已确认按建议实施
- 禁止范围：不改 `minutes_prompts.py` / `minutes_generator.py` 融合逻辑；不改导出默认过滤；不把已保存的 `send_user_notes=false` 改回开启
- 必须执行的最终验证：见最终验证表

## 任务

- [x] 任务 1：确认框按设置披露「我的笔记」且不再提供勾选
  - 对应需求/场景：纪要确认按设置披露我的笔记 / 默认开启且本场有笔记；纪要确认按设置披露我的笔记 / 开关关闭且本场有笔记；纪要确认按设置披露我的笔记 / 本场没有笔记
  - 前置依赖：无
  - 目标文件/符号：`sayink/ui/meeting_workspace_chrome.py` `confirm_remote_ai_consent`；`tests/test_opt_meeting_ui.py`；`tests/test_meeting_ux.py`
  - 允许修改：确认框文案、参数、返回值；上述测试
  - 禁止修改：纪要提示词、导出过滤
  - 实施步骤：先改测试并观察失败；再改确认框，去掉勾选，按开关和是否有笔记披露
  - 失败测试或已批准替代验证：确认框不再有勾选；开启时披露发送；关闭时披露不发送；空笔记不列入本场清单
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py tests/test_meeting_ux.py::test_mixed_batch_checks_the_remote_notes_choice_before_any_job`
  - 预期结果：上述测试通过
  - 质量层/证据：functional + visual spec_assertion；consent-notes-on / consent-notes-off
  - 迁移/回滚：恢复勾选即可
  - 完成定义：确认框行为与场景一致，相关测试通过
  - 负责人/冲突说明：与任务 2 共享 `_ask_remote_minutes`，顺序执行

- [x] 任务 2：确认后不改写已保存的笔记开关，并按开关记录授权范围
  - 对应需求/场景：确认不改写已保存的笔记开关 / 已关闭配置确认后仍关闭；确认不改写已保存的笔记开关 / 默认开启确认后仍开启
  - 前置依赖：任务 1
  - 目标文件/符号：`sayink/ui/meeting_page_delegates.py` `_ask_remote_minutes`；`sayink/ui/meeting_page.py` `_generate` `_generate_selected_meetings`；`sayink/ui/meeting_speaker_actions.py` 批量重生成确认
  - 允许修改：确认入口参数、范围记录、是否有笔记的判断
  - 禁止修改：`_resolve_include_notes` 的撤回规则；配置默认值以外的迁移
  - 实施步骤：先补确认后开关保持不变的失败测试；再让确认只记录范围，并把会议 id 传入以判断是否有笔记
  - 失败测试或已批准替代验证：关闭配置确认后仍为 false；默认开启确认后仍为 true
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py tests/test_eval_p01_p14_regressions.py`
  - 预期结果：开关不被确认改写，远端范围仍按开关记录
  - 质量层/证据：functional + compatibility
  - 迁移/回滚：不改已保存关闭值
  - 完成定义：确认不再回写开关，测试通过
  - 负责人/冲突说明：依赖任务 1 的确认框返回值

- [ ] 任务 3：保留设置排除开关，并更新说明、README 与回归
  - 对应需求/场景：设置开关仍可排除笔记外发 / 关闭后排队任务不带笔记；设置开关仍可排除笔记外发 / 原文精整与本机模型边界不变
  - 前置依赖：任务 2
  - 目标文件/符号：`sayink/ui/settings_pages/polish.py`；`README.md`；`tests/test_readme_features.py`；`tests/test_readme_f09_consistency.py`；`tests/test_eval_f01_f08_regressions.py`；`tests/test_opt_hud_settings.py`
  - 允许修改：设置说明、README 纪要外发段落、相关测试断言
  - 禁止修改：排队撤回实现，除非测试证明被本次改动破坏
  - 实施步骤：更新设置说明与 README；跑撤回、精整、自动生成确认回归
  - 失败测试或已批准替代验证：README 不再写由弹窗勾选决定；关闭后排队任务不带笔记
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_readme_features.py tests/test_readme_f09_consistency.py tests/test_eval_f01_f08_regressions.py tests/test_opt_hud_settings.py tests/test_notes_revoke_sticky.py`
  - 预期结果：文档与回归通过
  - 质量层/证据：functional
  - 迁移/回滚：文档可回退
  - 完成定义：设置开关仍可用，README 与实现一致
  - 负责人/冲突说明：无

## 集成顺序

任务 1 → 任务 2 → 任务 3。共享确认入口，不并行。

## 最终验证

| 命令/动作 | 覆盖范围 | 预期结果 |
|---|---|---|
| `py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py tests/test_meeting_ux.py tests/test_eval_p01_p14_regressions.py tests/test_eval_f01_f08_regressions.py tests/test_opt_hud_settings.py tests/test_notes_revoke_sticky.py tests/test_readme_features.py tests/test_readme_f09_consistency.py` | 确认披露、开关保持、撤回、README | 全部通过 |
| `openspec validate "minutes-notes-default-disclosure" --type change --json` | 变更工件结构 | `items[].valid` 全为 true |
