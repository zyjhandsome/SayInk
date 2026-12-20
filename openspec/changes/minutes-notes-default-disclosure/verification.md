# 远端纪要默认发送我的笔记：验证报告

## 范围与状态
- 状态源：`openspec/changes/minutes-notes-default-disclosure/`
- 风险/闸门：High；规格闸门与实现闸门已由 user 批准，绑定 sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47
- 提交/差异：工作区未提交。HEAD `4d7c62e6c60da917f820ae368e70169a0d78fc61`，分支 `zyjhandsome/clarify-notes-meaning`

## 运行与静态证据
| 时间 | 命令/动作 | 退出码/结果 | 失败数 | 覆盖范围 |
|---|---|---|---|---|
| 2026-12-20T05:40:44Z | `py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py::test_meeting_3_remote_consent_disclosure_exclude_notes_and_batch_copy tests/test_opt_meeting_ui.py::test_remote_consent_keeps_saved_notes_off_and_omits_empty_notes tests/test_opt_meeting_ui.py::test_missing_meeting_record_discloses_notes_fail_closed tests/test_opt_meeting_ui.py::test_batch_generate_flushes_unsaved_notes_before_consent tests/test_meeting_ux.py::test_mixed_batch_checks_the_remote_notes_choice_before_any_job tests/test_eval_p01_p14_regressions.py::test_p02_switching_ai_services_reconfirms_expanded_minutes_and_notes_scope` | exit 0 / 7 passed | 0 | 确认披露、关闭保持、精整不提笔记、空笔记关闭、失败关闭、批量先保存草稿 |
| 2026-12-20T05:41:02Z | `py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_readme_features.py tests/test_readme_f09_consistency.py tests/test_eval_f01_f08_regressions.py tests/test_opt_hud_settings.py tests/test_notes_revoke_sticky.py` | exit 1 / 100 passed / 1 failed | 1 | 任务 3 文档与回归；失败项为未归档 change 目录 |
| 2026-12-20T05:41:41Z | `py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py tests/test_meeting_ux.py tests/test_eval_p01_p14_regressions.py tests/test_eval_f01_f08_regressions.py tests/test_opt_hud_settings.py tests/test_notes_revoke_sticky.py tests/test_readme_features.py tests/test_readme_f09_consistency.py` | exit 1 / 245 passed / 1 failed | 1 | 计划最终套件；失败项为未归档 change 目录 |
| 2026-12-20T05:40:45Z | `py -3.10 -m ruff check sayink sayink_build tools tests build.py build_release.py installer/build_installer.py run.py` | exit 0 / All checks passed | 0 | CI ruff |
| 2026-12-20T05:41:03Z | `openspec validate "minutes-notes-default-disclosure" --type change --json` | exit 0 / items[].valid true | 0 | 变更工件结构 |
| 2026-12-20T05:45:36Z | `node validate_delivery_change.mjs openspec/changes/minutes-notes-default-disclosure --visual-report openspec/changes/minutes-notes-default-disclosure/visual-evidence.md --expected-visual-revision sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47` | exit 0 / PASS | 0 | 工件与视觉证据 |

### 主验证证据（机器锚点，标签稳定勿改）
- 命令：`py -3.10 -B -X utf8 -m pytest -q --tb=short tests/test_opt_meeting_ui.py tests/test_meeting_ux.py tests/test_eval_p01_p14_regressions.py tests/test_eval_f01_f08_regressions.py tests/test_opt_hud_settings.py tests/test_notes_revoke_sticky.py tests/test_readme_features.py tests/test_readme_f09_consistency.py`
- 时间：2026-12-20T05:41:41Z
- 结果：exit 1 / 245 passed / 1 failed

- 命令：`openspec validate "minutes-notes-default-disclosure" --type change --json`
- 时间：2026-12-20T05:41:03Z
- 结果：exit 0 / items[].valid 全为 true

## 需求验证
| 需求/场景 | 实现证据 | 验证方式 | 结果 |
|---|---|---|---|
| 纪要确认按设置披露我的笔记 / 默认开启且本场有笔记 | `confirm_remote_ai_consent` 无勾选，披露将发送笔记 | `test_meeting_3_remote_consent_disclosure_exclude_notes_and_batch_copy` 与截图 `visual/consent-notes-on.png` | 通过 |
| 纪要确认按设置披露我的笔记 / 开关关闭且本场有笔记 | 关闭披露，请求不含笔记 | `test_remote_consent_keeps_saved_notes_off_and_omits_empty_notes` 与截图 `visual/consent-notes-off.png` | 通过 |
| 纪要确认按设置披露我的笔记 / 本场没有笔记 | 空笔记不列入本场清单；开关开时补充之后会议按设置发送；开关关时确认框不提「我的笔记」 | `test_remote_consent_keeps_saved_notes_off_and_omits_empty_notes` | 通过 |
| 确认不改写已保存的笔记开关 / 已关闭配置确认后仍关闭 | `_ask_remote_minutes` 不再回写 `send_user_notes` | 确认后读取配置仍为 false；本机 `~/.sayink/config.json` 仍为 false | 通过 |
| 确认不改写已保存的笔记开关 / 默认开启确认后仍开启 | 确认后开关保持 true，请求可带笔记 | `test_meeting_3_remote_consent_disclosure_exclude_notes_and_batch_copy` | 通过 |
| 设置开关仍可排除笔记外发 / 关闭后排队任务不带笔记 | 设置开关与撤回逻辑未改 | `tests/test_eval_f01_f08_regressions.py`、`tests/test_notes_revoke_sticky.py` 在最终套件中通过 | 通过 |
| 设置开关仍可排除笔记外发 / 原文精整与本机模型边界不变 | 精整确认不提笔记；本机路径未改 | `test_meeting_3_remote_consent_disclosure_exclude_notes_and_batch_copy`、`test_p02_switching_ai_services_reconfirms_expanded_minutes_and_notes_scope` | 通过 |

## 视觉证据（`quality_profiles.visual=required` 时）
- Visual report：`openspec/changes/minutes-notes-default-disclosure/visual-evidence.md`
- Source artifact revision：sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47
- Assessment mode：spec_assertion
- Baseline / substitute：n/a
- Capture context：Qt offscreen + Microsoft YaHei，desktop dialog，zh-CN，dark
- Required states：consent-notes-on pass；consent-notes-off pass
- Visual validator：`node validate_delivery_change.mjs openspec/changes/minutes-notes-default-disclosure --visual-report openspec/changes/minutes-notes-default-disclosure/visual-evidence.md --expected-visual-revision sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47` exit 0
- G9 Visual Evidence：pass
- Accepted differences / coverage gaps：无像素基线；以规格断言和截图为准

## 规格一致性
- 工具/审查：逐条对照 delta spec 与实现
- 完整性：三条需求、七个场景均有实现与测试
- 正确性：确认框按设置披露；确认不改写开关；设置排除仍有效；记录缺失或读取失败按有笔记披露
- 一致性：README 写明默认发送，且仅在有笔记时确认框写明是否发送；设置说明已改为默认发送、可关闭

## 代码审查
### 阻塞项
- 计划最终套件未全绿：`tests/test_readme_features.py::TestReadmeReliabilityPromises::test_feedback_entry_and_truth_source_are_documented` 要求 `openspec/changes/` 下无未归档变更。当前活跃 change 目录导致该断言失败。本技能不得归档。
### 警告项
- 独立审查 `5cbf4c56-a421-4b67-92fc-28e56f7f02a5` 结论 warn，无 CRITICAL。审查当时的三条警告已核对并处理：记录缺失或读取失败改为按有笔记披露；批量生成确认前先保存草稿；补上空笔记且开关关闭、精整不提笔记、读取失败的断言。上述跟进测试已通过。
### 建议项
- `sayink/config.py` 注释已改为由设置页编辑开关，默认开启。
- README 已限定「有笔记时，确认框会写明是否发送」。
- 自动生成确认仍按设计保留原文，未改 `sayink/ui/settings_window.py`。

## 降级项与残余风险
- 跳过/降级检查：无
- 批准/原因：无
- 覆盖缺口：最终套件因未归档 OpenSpec change 失败；任务 3 验证命令因此未全绿；verified 收尾尚未完成

## 最终闸门
- 运行/静态检查：失败
- 规格核对：通过
- 代码审查：警告（独立审查 warn，无 CRITICAL；跟进项已处理）
- G9 视觉证据：通过
- 是否达到已验证：否
- OpenSpec 归档：blocked(最终验证未全绿)

## 资产回写
- 已更新：`README.md` 纪要外发段落；设置页说明；`sayink/config.py` 注释
- 无需回写，原因：canonical specs 留待归档
