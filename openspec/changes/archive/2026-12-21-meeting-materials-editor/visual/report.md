# Delivery Visual Evidence

| 字段 | 取值 |
|---|---|
| schema | delivery-visual-evidence/v1 |
| producer | delivery-execute-verify |
| state_owner | openspec_change |
| change_dir | .. |
| source_artifact_revision | sha256:9d1e4e548b05e178ca16ceb6a8caa33cd1d2b09e3a7b739bb0fe4d609e7c4446 |
| assessment_mode | spec_assertion |
| final_visual_result | pass |
| adapter / browser | Qt offscreen MainWindow / QDialog |
| viewport / device_scale_factor | 请求 1024×680 与 880×580；offscreen 实际抓取 800×680 与 800×580 / 1.0 |
| locale / timezone / theme | zh-CN / Asia/Shanghai / light+dark |
| font_ready_condition | QT_QPA_FONTDIR=C:\Windows\Fonts；DengXian fallback |
| animation_policy | 静态截图，无动画 |
| data_fixture / dynamic_masks | 虚构已结束会议；含参会人、议程、我的笔记和 1 处标记 |

- baseline_source / substitute_standard：n/a
- Implementation gate reference：user / 2026-12-20T14:18:03Z / sha256:9d1e4e548b05e178ca16ceb6a8caa33cd1d2b09e3a7b739bb0fe4d609e7c4446

### Required state evidence

| id | route | state | baseline_path | baseline_digest | current_path | current_digest | diff_path | diff_digest | assertion | policy | result |
|---|---|---|---|---|---|---|---|---|---|---|---|
| VIS-01 | meeting/detail | ended-default-light | n/a | n/a | ended-default-light.png | 3d57a346ff925754135c6118b12a5930dd283652ed7412a33d08d3901b985454 | n/a | n/a | 已结束会议默认只显示「会议资料」摘要，详情列无参会人/议程/笔记/标记表单，纪要仍可读 | strict | pass |
| VIS-02 | meeting/detail | ended-default-dark | n/a | n/a | ended-default-dark.png | a5e5bdd42d783d973a2e7e1cc634daf3a200d1c801f9b5dc5d08a1929d1bd5d6 | n/a | n/a | 深色主题下默认态同样只显示摘要，详情列无资料表单 | strict | pass |
| VIS-03 | meeting/detail | editor-open-light | n/a | n/a | editor-open-light.png | 8628d855683d8da64c7733b1e1572f61c6c81bef05c4c808130a95cfb6a5443f | n/a | n/a | 弹窗含参会人、议程、我的笔记，并列出标记与时间 | strict | pass |
| VIS-04 | meeting/detail | editor-open-dark | n/a | n/a | editor-open-dark.png | 3a0d3976028b284e3c1da36f4f32a7d80d0bfdad0f8350d07f710765e06e7ea6 | n/a | n/a | 深色主题弹窗字段可读，含参会人、议程、我的笔记和标记 | strict | pass |
| VIS-05 | meeting/detail | saved-summary-light | n/a | n/a | saved-summary-light.png | eb8ba7b48dc6151389dbb414c5353dd2fcc3b23c8f7660e98f9c4bf2df3829a2 | n/a | n/a | 保存后摘要仍列出已保存种类，详情列不展开表单 | strict | pass |
| VIS-06 | meeting/detail | ended-default-narrow | n/a | n/a | ended-default-narrow.png | 39cf7022a2be09d7a6aa8ca5dba00ab352bcfa1e8fcaaf50f3d89227ab691613 | n/a | n/a | 窄窗默认态只显示摘要，详情列无资料表单 | strict | pass |
| VIS-07 | meeting/detail | editor-open-narrow | n/a | n/a | editor-open-narrow.png | 19de0374ad3f21f81cb17fed9af76ebd8452e96179a8dc3b1611de389cb3761d | n/a | n/a | 窄窗可打开资料弹窗，且含参会人、议程、我的笔记和标记 | strict | pass |
