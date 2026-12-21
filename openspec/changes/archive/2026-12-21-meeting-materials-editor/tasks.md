# 会后会议资料独立编辑：实施任务清单

## 执行规则

- 权威状态源：`openspec/changes/meeting-materials-editor/`
- 风险/闸门：Standard / medium。规格闸门已批准。实现闸门待用户批准后才能改产品代码。
- 禁止范围：`sayink/meeting_store.py` 资料字段语义、`sayink/minutes_prompts.py`、远端确认、`meeting.send_user_notes`、会中 `_user_notes` 布局、开始卡选填项。
- 必须执行的最终验证：见最终验证表。
- 测试环境：先设置 `QT_QPA_PLATFORM=offscreen` 与 `PYTHONDONTWRITEBYTECODE=1`，再运行下列 pytest。
- 任务全部未勾选是计划阶段的预期状态；勾选属于 Execute。

## 1. 摘要入口与弹窗编辑

- [x] 1.1 会后详情只显示摘要，点击打开资料弹窗并保存；验证：默认态、打开弹窗、保存后摘要和空资料提示测试通过
  - 对应需求/场景：会后阅读页只显示会议资料摘要 / 打开已结束会议；会后阅读页只显示会议资料摘要 / 空资料仍提示可补充；会后阅读页只显示会议资料摘要 / 窄窗同样只显示摘要；点击摘要打开资料编辑弹窗 / 打开已有资料；点击摘要打开资料编辑弹窗 / 有标记时列出标记；点击摘要打开资料编辑弹窗 / 保存成功后更新摘要
  - 前置依赖：无
  - 目标文件/符号：`sayink/ui/meeting_dialogs.py` `_MeetingMaterialsDialog`；`sayink/ui/meeting_page.py` `MeetingPage._build_browse`、打开资料弹窗函数、`reapply_theme`；`sayink/ui/meeting_workspace_chrome.py` `show_materials`、`on_materials_toggled`、`_sync_materials_and_overlay`；`README.md` 第 105 行；`tests/test_audit_ui_meeting.py` `test_c10_materials_default_collapsed_and_zero_overlap_across_sizes`；`tests/test_meeting_reliability.py` `test_saved_notes_marks_and_agenda_remain_available`
  - 允许修改：上述 UI 文件中的会后资料入口、弹窗和摘要；README 会后会议资料表述；本任务列出的测试；为本任务新增的资料弹窗测试
  - 禁止修改：存储字段、提示词、远端披露、会中笔记控件、开始卡
  - 实施步骤：先改 `test_c10` 和资料找回测试，使其要求详情列无内联表单、点击摘要后弹窗可见，并观察失败；再新增 `_MeetingMaterialsDialog`，把参会人、议程、笔记、标记控件迁入弹窗并保留页面属性名；摘要点击改为打开弹窗；更新 README；采集 VIS-01 至 VIS-07
  - 失败测试或已批准替代验证：已结束会议默认看不到资料表单；空资料摘要含补充提示；点击摘要后弹窗显示参会人、议程、我的笔记和标记；保存后摘要更新且详情列仍不展开表单
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_audit_ui_meeting.py::test_c10_materials_default_collapsed_and_zero_overlap_across_sizes tests/test_meeting_reliability.py::test_saved_notes_marks_and_agenda_remain_available`
  - 预期结果：上述测试通过；详情列默认态纪要区高度不低于 200px；弹窗打开后详情列仍无资料表单
  - 质量层/证据：functional + visual。baseline `n/a（spec_assertion）`；route `meeting/detail`；state 为 VIS-01 至 VIS-07；viewport 为 offscreen 1024×680 与 880×580，light/dark 按矩阵；diff policy `spec_assertion`；evidence path 见 `design.md` 视觉矩阵；报告 `openspec/changes/meeting-materials-editor/visual/report.md`
  - 迁移/回滚：无数据迁移。回滚时恢复内联表单和 README 原句
  - 完成定义：会后默认只见摘要，点击可在弹窗中查看并保存资料，README 与该行为一致，本任务测试通过
  - 负责人/冲突说明：与 2.1、3.1 共享会议页和资料控件，必须顺序执行

## 2. 未保存与失败拦截

- [x] 2.1 未保存或保存失败时自动打开资料弹窗，并阻止离开和生成；验证：自动打开、失败保留输入、切会和生成拦截测试通过
  - 对应需求/场景：未保存或保存失败时自动打开资料弹窗 / 未保存笔记自动打开；未保存或保存失败时自动打开资料弹窗 / 保存失败保留输入；资料保存失败阻止离开和生成 / 离开前保存失败；资料保存失败阻止离开和生成 / 生成前保存失败
  - 前置依赖：1.1
  - 目标文件/符号：`sayink/ui/meeting_workspace_chrome.py` `show_materials`、`save_record_notes`；`sayink/ui/meeting_page.py` `try_leave`、`flush_all_drafts`、`unsaved_exit_draft`、`_generate`；`sayink/ui/meeting_page_delegates.py` `_save_participants`、`_save_agenda`；`tests/test_meeting_reliability.py` `test_refresh_keeps_notes_that_have_not_been_saved_yet`、`test_failed_record_note_save_stays_on_this_meeting`；`tests/test_meeting_ux.py` `test_search_preserves_unsaved_materials_until_retry`、`test_exit_draft_saves_an_edited_agenda`
  - 允许修改：未保存自动打开、关闭前保存、失败保持弹窗；上述测试及为本场景新增的测试
  - 禁止修改：保存函数的字段语义；生成提示词；远端确认
  - 实施步骤：先补未保存自动打开和保存失败保持弹窗的失败测试；再让 `show_materials`、关闭弹窗、`try_leave` 和生成前刷新在失败时打开弹窗并保留输入
  - 失败测试或已批准替代验证：未保存笔记在展示已结束会议时弹窗自动打开且内容仍在；保存失败后弹窗保持打开并提示尚未保存；切会失败时仍停在当前会议；生成前保存失败时不开始生成
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_meeting_reliability.py::test_refresh_keeps_notes_that_have_not_been_saved_yet tests/test_meeting_reliability.py::test_failed_record_note_save_stays_on_this_meeting tests/test_meeting_ux.py::test_search_preserves_unsaved_materials_until_retry tests/test_meeting_ux.py::test_exit_draft_saves_an_edited_agenda tests/test_opt_meeting_ui.py::test_batch_generate_flushes_unsaved_notes_before_consent`
  - 预期结果：上述测试通过；失败路径保留输入并阻止离开或生成
  - 质量层/证据：functional
  - 迁移/回滚：恢复自动展开和原离开拦截即可
  - 完成定义：未保存和失败路径都会打开弹窗，离开和生成拦截仍有效
  - 负责人/冲突说明：依赖 1.1 的弹窗打开函数，不并行

## 3. 标记跳转

- [x] 3.1 弹窗内点击标记后跳到文字稿并关闭弹窗；验证：标记跳转测试通过
  - 对应需求/场景：弹窗内标记可跳到文字稿 / 点击标记定位原话
  - 前置依赖：2.1
  - 目标文件/符号：`sayink/ui/meeting_page.py` `_on_notes_link`、`_jump_to_transcript`；`sayink/ui/meeting_dialogs.py` `_MeetingMaterialsDialog` 标记列表；`tests/test_batch3_meeting_db_floating.py` `test_record_marks_ts_link_jumps_to_transcript_segment`
  - 允许修改：弹窗内标记点击后的保存、跳转和关闭；该跳转测试
  - 禁止修改：文字稿时间定位算法，除非测试证明被本次改动破坏
  - 实施步骤：先改标记跳转测试，要求从已打开的资料弹窗点击标记后进入文字稿且弹窗关闭；再在跳转前按关闭规则保存，成功后跳转并关闭，失败则保持弹窗
  - 失败测试或已批准替代验证：点击标记后详情页切到文字稿并定位到对应时间，资料弹窗关闭
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_batch3_meeting_db_floating.py::TestMeetingControllerAndPagePolish::test_record_marks_ts_link_jumps_to_transcript_segment`
  - 预期结果：标记跳转测试通过，弹窗在成功跳转后关闭
  - 质量层/证据：functional
  - 迁移/回滚：恢复标记点击只跳转、不关闭弹窗的旧行为
  - 完成定义：弹窗内标记可定位原话并关闭弹窗
  - 负责人/冲突说明：依赖 2.1 的关闭前保存，不并行

## 4. 会中、纪要和导出兼容

- [x] 4.1 会中笔记入口、纪要读取和完整导出保持不变；验证：会中不打开会后弹窗，导出仍含资料，生成仍读取已保存资料
  - 对应需求/场景：资料内容继续用于纪要和导出 / 生成纪要仍读取已保存资料；资料内容继续用于纪要和导出 / 完整导出仍包含资料；会中资料入口保持不变 / 会议进行中仍在右侧记录
  - 前置依赖：3.1
  - 目标文件/符号：`sayink/ui/meeting_live_controller.py` `enter_live`、`_user_notes`；`sayink/meeting_session.py` `supplements_markdown`；`tests/test_meeting_reliability.py` `test_saved_notes_marks_and_agenda_remain_available`、`test_live_notes_are_written_again_when_the_first_save_does_not_land`；`tests/test_meeting_ux.py` `test_updating_materials_while_generating_notifies_user`；`tests/test_meeting_reliability.py` 会中不打开会后弹窗的新增断言
  - 允许修改：会中路径上阻止打开会后弹窗的防护；本任务列出的回归测试和会中断言。不改 `supplements_markdown` 与提示词实现，除非回归证明入口改动破坏了读取
  - 禁止修改：`sayink/minutes_prompts.py`、远端发送范围、会中右侧笔记布局
  - 实施步骤：先补会中打开会议页时不出现会后资料弹窗、右侧仍可记笔记的失败测试；再确认生成和导出仍读已保存资料；跑本任务回归
  - 失败测试或已批准替代验证：进行中会议右侧可记录我的笔记，且不打开会后资料弹窗；完整导出仍含议程、我的笔记和标记；生成中修改已保存资料仍提示本次生成使用开始时的资料
  - 验证命令/动作：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_meeting_reliability.py::test_saved_notes_marks_and_agenda_remain_available tests/test_meeting_reliability.py::test_live_notes_are_written_again_when_the_first_save_does_not_land tests/test_meeting_ux.py::test_updating_materials_while_generating_notifies_user`
  - 预期结果：上述测试通过；会中不打开会后资料弹窗；导出和生成仍使用已保存资料
  - 质量层/证据：functional + compatibility
  - 迁移/回滚：去掉会中防护即可；导出和提示词本次不改
  - 完成定义：会中入口、纪要读取和完整导出与改前用途一致
  - 负责人/冲突说明：依赖前序弹窗行为，不并行

## 集成顺序

1.1 → 2.1 → 3.1 → 4.1。四项共享会议页资料控件和弹窗状态，不并行。

## 最终验证

| 命令/动作 | 覆盖范围 | 预期结果 |
|---|---|---|
| `py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_audit_ui_meeting.py::test_c10_materials_default_collapsed_and_zero_overlap_across_sizes tests/test_meeting_reliability.py tests/test_meeting_ux.py tests/test_batch3_meeting_db_floating.py tests/test_opt_meeting_ui.py` | 摘要、弹窗、保存失败、标记跳转、会中笔记、导出和生成前刷新 | 全部通过 |
| `openspec validate "meeting-materials-editor" --type change --json` | 变更工件结构 | `items[].valid` 全为 true |
| 按 `design.md` 视觉矩阵采集 VIS-01 至 VIS-07，并写入 `openspec/changes/meeting-materials-editor/visual/report.md` | 默认态、打开弹窗、保存后摘要、窄窗、深浅主题 | 各必测状态的外观断言成立 |

未归档期间，`tests/test_readme_features.py::TestReadmeReliabilityPromises::test_feedback_entry_and_truth_source_are_documented` 与 `tests/test_quality_q01_q10_regressions.py::test_q03_openspec_changes_archived_and_ci_enforces_ruff_and_parallel_runner` 会因本变更目录仍在 `openspec/changes/` 而失败。这两项不列入本变更实施期最终验证；归档后再跑。

## Workflow follow-up

- 实现验证通过后，再按用户要求归档本变更。
- 归档后重跑上述两项 OpenSpec 守卫测试。
