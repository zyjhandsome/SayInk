# Delivery Visual Evidence

| 字段 | 取值 |
|---|---|
| schema | delivery-visual-evidence/v1 |
| producer | delivery-execute-verify |
| state_owner | openspec_change |
| change_dir | . |
| source_artifact_revision | sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47 |
| assessment_mode | spec_assertion |
| final_visual_result | pass |
| adapter / browser | Qt offscreen QMessageBox |
| viewport / device_scale_factor | desktop dialog / 1.0 |
| locale / timezone / theme | zh-CN / Asia/Shanghai / dark |
| font_ready_condition | Microsoft YaHei loaded for offscreen capture |
| animation_policy | dialog shown without animation capture |
| data_fixture / dynamic_masks | fictional meeting; notes_user written after request_end |

- baseline_source / substitute_standard：n/a
- Implementation gate reference：user / 2026-12-20T05:15:48Z / sha256:329320832bede186e389135c9125496d1a513204b3e14b6fac8034b7de873b47

### Required state evidence

| id | route | state | baseline_path | baseline_digest | current_path | current_digest | diff_path | diff_digest | assertion | policy | result |
|---|---|---|---|---|---|---|---|---|---|---|---|
| consent-notes-on | 会议页生成纪要确认框 | 开关开且有笔记 | n/a | n/a | visual/consent-notes-on.png | 35e1e013dc3e0ff305e8141d5a7f262af45ffd1d3fb462da60908a851bf2bbbb | n/a | n/a | 确认框无「发送时包含「我的笔记」」勾选，文案含「将同时发送「我的笔记」」 | strict | pass |
| consent-notes-off | 会议页生成纪要确认框 | 开关关且有笔记 | n/a | n/a | visual/consent-notes-off.png | e7a06817bf06dae1604156031884f5fc2a6940b08fbda615ba1f1ba9eba7e3ad | n/a | n/a | 确认框无勾选，文案含「本次不发送「我的笔记」」 | strict | pass |
