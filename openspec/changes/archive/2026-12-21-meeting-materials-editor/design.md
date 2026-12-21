# 会后会议资料独立编辑：技术实施计划

## Context

见 `proposal.md` 的 Why / What Changes。当前会后详情列在 `MeetingPage._build_browse` 中把 `_materials_toggle`、`_materials_scroll` 和资料表单叠在播放器与纪要之上。`show_materials` 负责填入参会人、议程、笔记和标记，并在笔记未保存时勾选展开。`on_materials_toggled` 显示或隐藏滚动区。`_sync_materials_and_overlay` 把展开高度限制在页高 28%，且夹在 108–200px。保存仍读取页面上的 `_participants_edit`、`_materials_agenda`、`_record_notes`。`try_leave`、`flush_all_drafts`、`unsaved_exit_draft` 和生成前刷新都走这些保存函数。标记点击走 `_on_notes_link` → `_jump_to_transcript`。会议页已有 `QDialog` 子类 `_SegmentTextDialog`，保存失败时保持打开。

计划深度：紧凑。原因是 Standard / medium、单页 UI、文件集有界、不改存储和提示词契约。就绪审查仍跑 G1–G3、G5、G8。

## Goals / Non-Goals

**Goals:**
- 会后详情列只留一行会议资料摘要，阅读区不再被资料表单压矮。
- 点击摘要打开模态弹窗，查看和修改参会人、议程、我的笔记和标记。
- 未保存或保存失败时自动打开弹窗并保留输入；离开和生成前继续拦截。
- 弹窗内点标记后跳到文字稿并关闭弹窗。

**Non-Goals:**
- 不改会中右侧笔记、开始卡选填项、远端发送范围。
- 不改 `meeting_store` 字段语义、`minutes_prompts` 契约、导出字段。
- 不把资料弹窗用于进行中的会议。

## 已批准目标与约束

- 目标：会后阅读页不再因展开会议资料而压缩纪要；用户仍能查看、补填和保存参会人、议程、我的笔记与标记。
- 非目标：不取消文字稿与纪要；不删会中笔记和开始卡；不改远端披露；不改存储、导出和提示词拼装。
- 风险/闸门：Standard / medium。规格闸门已由 user 于 2026-12-20T14:09:31Z 批准，绑定 `sha256:5d7afdf1550f8b3e19dbfdae1010c4599d2a50bb04ffa3bccdc46f7a3d673618`。实现闸门待批准。禁止修改 `sayink/meeting_store.py` 资料字段语义、`sayink/minutes_prompts.py`、远端确认与 `meeting.send_user_notes`。

## 已刷新代码事实

核对时间：2026-12-20。分支 `zyjhandsome/seapen`，HEAD `b4df1cc5b503d33a53d81b787f8a6933247faf8b`。Codebase Memory 项目 `C-Users-zyjhandsome-orca-workspaces-VoiceInk-seapen` 状态 ready，索引时间 2026-12-20T14:08:13Z，下列路径 coverage 为 `no_recorded_issue` / `metadata_match`。

| 结论 | 证据 | 新鲜度 |
|---|---|---|
| 会后资料默认折叠，点击后在详情列展开表单 | `MeetingPage._build_browse` 约 825–891 行；`on_materials_toggled` 1225–1228 行；README 第 105 行「默认折叠为单行摘要条，点击可展开」 | HEAD `b4df1cc`，本轮 Memory 重读 |
| 展开高度上限为页高 28%，夹在 108–200px | `_sync_materials_and_overlay` 404–409 行 | 同上 |
| 摘要文案在有资料时列出种类，空资料时提示补充参会人 / 议程 / 我的笔记 | `show_materials` 1231–1323 行 | 同上 |
| 未保存笔记会自动勾选展开 | `show_materials` 中 `unsaved and not page._materials_toggle.isChecked()` | 同上 |
| 保存读取页面控件 | `_save_participants` 225–241 行；`_save_agenda` 243–259 行；`save_record_notes` 1365–1387 行 | 同上 |
| 离开、生成前会保存资料 | `try_leave` 3503–3522 行；`flush_all_drafts` 1204–1218 行；`_generate` 在刷新失败时提示「会议资料尚未保存，请先保存后再生成。」 | 同上 |
| 标记链接跳到文字稿时间 | `_on_notes_link` 2902–2908 行；`_jump_to_transcript` 2930–2973 行 | 同上 |
| 资料进入纪要提示词和完整导出 | `build_user_prompt` 697–728 行；`supplements_markdown` 3914–3928 行 | 同上 |
| 会中笔记控件是 `_user_notes`，进入实时页走 `enter_live` | `MeetingLiveController.enter_live` 856–889 行 | 同上 |
| 现有会议编辑框是 `QDialog`，测试用 `show()` 而不是阻塞 `exec()` | `_SegmentTextDialog`；`test_text_dialog_preserves_failed_draft_then_retries_and_can_restore` | 同上 |
| 布局回归覆盖 light/dark 与 1024×680、880×580 | `test_c10_materials_default_collapsed_and_zero_overlap_across_sizes` | 同上 |
| 窄窗单栏断点是窗口小于 680px 或工作区小于 580px | `MeetingPage.is_compact_single_pane` | 同上 |
| 未归档变更会使 README / 质量守卫失败 | `test_feedback_entry_and_truth_source_are_documented`；`test_q03_openspec_changes_archived_and_ci_enforces_ruff_and_parallel_runner` | 同上 |
| 当前只有本变更处于 active | `openspec list --json` 仅 `meeting-materials-editor` | 本轮 CLI |

简报「代码事实」仍成立，无需改写 proposal。

## 技术决策清单

| ID | 待决事项 | 决策归属 | 实质影响 | 选项与建议 | 状态 | 最终结论与记录 |
|---|---|---|---|---|---|---|
| D1 | 编辑层形态 | 用户 | 产品形态 | 模态弹窗 | decided | 规格闸门已批准：模态弹窗 |
| D2 | 标记点击后是否关闭弹窗 | 用户 | 跳转后阅读 | 跳转并关闭 | decided | 规格闸门已批准 |
| D3 | 未保存或失败是否自动打开 | 用户 | 草稿可见性 | 自动打开 | decided | 规格闸门已批准 |
| D4 | 空资料摘要文案 | 用户 | 入口可发现性 | 保留补充提示 | decided | 规格闸门已批准 |
| D5 | 控件是迁入弹窗还是复制一份 | Agent | 保存路径与测试入口 | 迁入弹窗并保留页面属性名 | decided | 见最终决策 |
| D6 | 弹窗用 `exec()` 还是模态 `show()` | Agent | 自动打开时不能卡住详情刷新 | 统一模态 `show()` | decided | 见最终决策 |
| D7 | 标记跳转前若保存失败 | Agent | 关闭规则与跳转规则同时成立 | 先保存，失败则不跳转、弹窗保持打开 | decided | 对齐简报「关闭弹窗时按现有离开规则保存」 |
| D8 | 进行中会议是否打开会后弹窗 | Agent | 会中入口不变 | 仅已结束会议打开 | decided | 规格要求会中不打开会后资料弹窗 |

无用户必决技术事项。无回 Frame 事项。

## 方案比较

### 方案 A：摘要条留在详情列，现有控件迁入模态弹窗

- 方案形态：详情列只保留 `_materials` 摘要按钮。`_participants_edit`、`_materials_agenda`、`_record_notes`、`_record_marks` 改挂到 `_MeetingMaterialsDialog`，页面属性名不变。点击摘要或未保存自动打开时，对弹窗 `setModal(True)` 后 `show()`。
- 收益：保存、离开、生成前刷新继续读同一组属性；测试仍可写这些控件；详情列高度恢复。
- 成本/风险：要改依赖展开滚动区的测试和 README；自动打开不能走会卡住刷新的 `exec()`。
- 可逆性：恢复内联表单即可回滚，无数据迁移。
- 验证方式：布局高度、弹窗控件、保存失败、标记跳转、导出回归。

### 方案 B：详情列保留隐藏表单，弹窗只做镜像编辑

- 方案形态：页面上仍创建资料控件并隐藏，弹窗复制一份再写回。
- 收益：旧测试若直接找页面控件，改动面看起来较小。
- 成本/风险：两套输入容易不同步；隐藏控件仍可能被布局或焦点路径碰到；保存失败时要同步两份草稿。
- 可逆性：高。
- 验证方式：双份状态一致性测试，成本高于 A。

### 方案 C：继续内联展开，只把高度上限再压低

- 方案形态：不改入口，只缩小展开高度。
- 收益：改动小。
- 成本/风险：用户已否定继续挤在同一列；规格要求详情列不得展开表单。
- 可逆性：高。
- 验证方式：高度断言，但不满足已批准规格。

## 最终决策

- 选定方案：A
- 选择理由：满足已批准的摘要加模态弹窗，并保住现有保存属性和离开拦截。
- 未选方案及原因：B 引入双份草稿；C 不满足规格。
- 决策来源 / 批准记录：产品形态来自规格闸门；D5–D8 为规格内可逆实现细节，由本计划记录。

## Decisions

1. 新增 `sayink/ui/meeting_dialogs.py` 中的 `_MeetingMaterialsDialog(QDialog)`。主题、边距和失败提示复用现有会议对话框做法，并实现 `reapply_theme`。
2. `_build_browse` 不再把资料表单和 `_materials_scroll` 放进详情列。摘要按钮保留 `_materials_toggle` 与 accessibleName「会议资料」，点击打开弹窗，不再切换展开/收起。
3. 页面继续暴露 `_participants_edit`、`_materials_agenda`、`_record_notes`、`_record_marks`，指向弹窗内控件，这样 `_save_participants`、`_save_agenda`、`save_record_notes` 不用改字段语义。
4. 打开弹窗统一走 `MeetingPage` 上的打开函数：已结束会议才打开；弹窗已显示时只刷新内容，不再开第二扇。`show_materials` 在未保存笔记时调用该打开函数，不再勾选展开。
5. 关闭弹窗前保存参会人、议程和会后笔记。任一失败则拒绝关闭，保留输入，并显示未保存提示。标记跳转同样先保存；失败则不跳转。
6. `try_leave`、`flush_all_drafts`、`unsaved_exit_draft`、生成前 `flush_all_drafts` 继续调用现有保存函数。保存失败时若弹窗未开，按规格自动打开。
7. 进行中会议不打开该弹窗。会中笔记仍用 `_user_notes`。
8. 测试打开弹窗后用 `show()` 断言，避免 offscreen 下 `exec()` 卡住。生产路径与测试路径使用同一打开函数。

## 集成方式与数据流/控制流

1. 打开已结束会议：`_sync_detail_header_and_audio` → `_show_materials` → `show_materials`。摘要可见，详情列不出现资料表单。若笔记未保存，打开资料弹窗并保留输入。
2. 用户点击摘要：打开弹窗，填入当前参会人、议程、我的笔记；有标记时列出标记和时间。
3. 用户修改后关闭：依次保存三个字段。成功则关闭并刷新摘要；失败则弹窗保持打开。
4. 用户点标记：先按关闭规则保存；成功后 `_jump_to_transcript`，再关闭弹窗。
5. 离开、切会、生成纪要：仍走 `try_leave` / `flush_all_drafts`。失败则留在当前会议，并打开弹窗。
6. 生成纪要和完整导出继续读已保存字段，不读弹窗是否打开。

## 接口与状态模型

- 不新增存储字段。弹窗状态只有：未创建、已打开、已关闭。
- 页面属性 `_materials_dialog` 指向当前弹窗；会议切换时关闭旧弹窗前先保存，失败则阻止切换。
- 摘要文案继续由 `show_materials` 生成，空资料保留「会议资料（补充参会人 / 议程 / 我的笔记）」。
- `_materials_scroll` 不再作为详情列展开区。依赖它可见性的测试改为断言详情列无表单、弹窗内有表单。

## 失败处理与可观测性

- 参会人、议程、笔记保存失败：沿用现有状态条文案「…尚未保存，输入已保留。」，并保持弹窗打开。
- 生成前刷新失败：沿用「会议资料尚未保存，请先保存后再生成。」
- 不新增日志通道。失败对用户可见即可。

## 兼容、迁移与回滚

- 无数据迁移。旧会议打开后仍能看到已保存资料。
- 回滚：恢复 `_build_browse` 内联表单和展开逻辑，删除资料弹窗。
- README 第 105 行改为：会后详情页「会议资料」只显示摘要，点击后在弹窗中查看和修改议程、标记与笔记。
- `docs/meeting-ux-audit-20261023.md` 是历史审计记录，本次不改。

## 安全与性能

- 不改远端发送、笔记披露和导出过滤。
- 不改长会议渲染路径。弹窗只在打开时展示本场资料。

## Risks / Trade-offs

- [测试仍假设点击摘要会展开 `_materials_scroll`] → 任务内同步改 `test_c10`、可靠性、UX、标记跳转测试。
- [自动打开若使用 `exec()` 会卡住详情刷新] → 统一模态 `show()`。
- [弹窗打开时主题切换] → 页面 `reapply_theme` 时若弹窗存在则调用其 `reapply_theme`。
- [未归档变更导致 README / Q03 守卫失败] → 实施期相关套件不把这两项当作本需求失败；归档后才要求通过。见警告项 W1。

## 验证策略

实施验证先设置 `QT_QPA_PLATFORM=offscreen` 与 `PYTHONDONTWRITEBYTECODE=1`，再运行 pytest。视觉证据在实现后采集，基线为 `n/a（spec_assertion）`，不安排改前基线截图。

### 质量画像

| profile | requirement/acceptance | task | validation |
|---|---|---|---|
| functional | 摘要、弹窗、未保存、标记跳转、离开和生成拦截 | 1.1、2.1、3.1、4.1 | 对应 pytest 场景 |
| visual | 详情列无内联表单；弹窗含参会人、议程、我的笔记；有标记时可见标记 | 1.1 | 视觉矩阵 VIS-01 至 VIS-07 |
| accessibility | not_required；保留现有 accessibleName | 1.1 | 摘要和弹窗控件仍有 accessibleName |
| performance | not_required | — | 不适用 |
| compatibility | 旧资料可打开；保存字段与导出不变；会中入口不变 | 4.1 | 导出与会中笔记回归 |

### Visual validation matrix

报告路径：`openspec/changes/meeting-materials-editor/visual/report.md`。截图目录：`openspec/changes/meeting-materials-editor/visual/`。`assessment_mode=spec_assertion`。`required_for_verified=yes` 的状态必须全部 pass。本变更不改共享或全局样式，无需另测变更外表面。

| ID | baseline/substitute | route | state | browser/viewport | diff policy | evidence path | required_for_verified | failure proves |
|---|---|---|---|---|---|---|---|---|
| VIS-01 | n/a（spec_assertion） | meeting/detail | ended-default-light | offscreen 1024×680 light | spec_assertion | openspec/changes/meeting-materials-editor/visual/ended-default-light.png | yes | 已结束会议默认态仍在详情列展开资料表单 |
| VIS-02 | n/a（spec_assertion） | meeting/detail | ended-default-dark | offscreen 1024×680 dark | spec_assertion | openspec/changes/meeting-materials-editor/visual/ended-default-dark.png | yes | 深色主题下默认态仍展开资料表单 |
| VIS-03 | n/a（spec_assertion） | meeting/detail | editor-open-light | offscreen 1024×680 light | spec_assertion | openspec/changes/meeting-materials-editor/visual/editor-open-light.png | yes | 打开后弹窗缺少参会人、议程或我的笔记 |
| VIS-04 | n/a（spec_assertion） | meeting/detail | editor-open-dark | offscreen 1024×680 dark | spec_assertion | openspec/changes/meeting-materials-editor/visual/editor-open-dark.png | yes | 深色主题下弹窗不可读或缺字段 |
| VIS-05 | n/a（spec_assertion） | meeting/detail | saved-summary-light | offscreen 1024×680 light | spec_assertion | openspec/changes/meeting-materials-editor/visual/saved-summary-light.png | yes | 保存后摘要未更新，或详情列又展开表单 |
| VIS-06 | n/a（spec_assertion） | meeting/detail | ended-default-narrow | offscreen 880×580 light | spec_assertion | openspec/changes/meeting-materials-editor/visual/ended-default-narrow.png | yes | 窄窗详情仍展开资料表单 |
| VIS-07 | n/a（spec_assertion） | meeting/detail | editor-open-narrow | offscreen 880×580 light | spec_assertion | openspec/changes/meeting-materials-editor/visual/editor-open-narrow.png | yes | 窄窗打不开资料弹窗，或弹窗缺字段 |

外观断言：
- 默认态 / 窄窗默认态：详情列可见「会议资料」摘要；不可见参会人、议程、我的笔记、标记编辑表单；播放器与纪要或文字稿仍在原位置。
- 打开编辑层：模态弹窗可见，且含参会人、议程、我的笔记；样例会议有标记时弹窗列出标记。
- 保存后摘要：摘要反映已保存种类；详情列仍不展开表单。

## 需求追溯

| 需求/场景 | 设计要素 | 任务 | 验证 |
|---|---|---|---|
| 会后阅读页只显示会议资料摘要 / 打开已结束会议 | 详情列只留摘要，表单迁入弹窗 | 1.1 | `test_c10` 改写后的默认态断言；VIS-01、VIS-02 |
| 会后阅读页只显示会议资料摘要 / 空资料仍提示可补充 | `show_materials` 空资料文案 | 1.1 | 空资料摘要断言 |
| 会后阅读页只显示会议资料摘要 / 窄窗同样只显示摘要 | 窄窗不恢复内联表单 | 1.1 | 880×580 断言；VIS-06 |
| 点击摘要打开资料编辑弹窗 / 打开已有资料 | 摘要点击打开弹窗 | 1.1 | 弹窗字段断言；VIS-03、VIS-04、VIS-07 |
| 点击摘要打开资料编辑弹窗 / 有标记时列出标记 | 弹窗列出标记 | 1.1 | 标记列表断言 |
| 点击摘要打开资料编辑弹窗 / 保存成功后更新摘要 | 关闭前保存并刷新摘要 | 1.1 | 保存后摘要断言；VIS-05 |
| 未保存或保存失败时自动打开资料弹窗 / 未保存笔记自动打开 | `show_materials` 自动打开 | 2.1 | 未保存自动打开测试 |
| 未保存或保存失败时自动打开资料弹窗 / 保存失败保留输入 | 失败保持打开 | 2.1 | 保存失败测试 |
| 弹窗内标记可跳到文字稿 / 点击标记定位原话 | 先保存再跳转并关闭 | 3.1 | 标记跳转测试 |
| 资料保存失败阻止离开和生成 / 离开前保存失败 | `try_leave` 失败拦截并打开弹窗 | 2.1 | 切会失败测试 |
| 资料保存失败阻止离开和生成 / 生成前保存失败 | `flush_all_drafts` 失败阻止生成 | 2.1 | 生成前刷新失败测试 |
| 资料内容继续用于纪要和导出 / 生成纪要仍读取已保存资料 | 不改提示词与生成读取 | 4.1 | 保存后生成仍提示资料更新的现有回归 |
| 资料内容继续用于纪要和导出 / 完整导出仍包含资料 | 不改 `supplements_markdown` | 4.1 | 导出含议程、笔记、标记 |
| 会中资料入口保持不变 / 会议进行中仍在右侧记录 | 会中不打开会后弹窗 | 4.1 | 会中 `_user_notes` 可见且会后弹窗未打开 |

## 已知风险与非目标

- 已知风险：见 Risks / Trade-offs 与警告项 W1。
- 非目标：会中布局、开始卡、远端披露、存储 schema、提示词契约。

## 实现就绪审查

### 结论

- 就绪
- 风险等级：medium
- 所需批准：实现闸门。批准前不得改产品代码。

### 阻塞项

- 无

### 警告项

- W1：本变更仍位于 `openspec/changes/meeting-materials-editor/` 时，`tests/test_readme_features.py::TestReadmeReliabilityPromises::test_feedback_entry_and_truth_source_are_documented` 与 `tests/test_quality_q01_q10_regressions.py::test_q03_openspec_changes_archived_and_ci_enforces_ruff_and_parallel_runner` 会失败。修正方式：实施期最终验证只跑本变更相关套件；归档后再跑这两项守卫。实现 go 若批准，只接受本条已展示警告。

### 建议项

- 实施时先改失败测试，再改 UI。
- 视觉证据在任务 1.1 完成后采集，不要提前伪造截图。

### 覆盖情况

| 需求/场景 | 技术计划 | 任务 | 验证 | 状态 |
|---|---|---|---|---|
| 会后阅读页只显示会议资料摘要 / 打开已结束会议 | 详情列只留摘要 | 1.1 | test_c10；VIS-01、VIS-02 | 已覆盖 |
| 会后阅读页只显示会议资料摘要 / 空资料仍提示可补充 | 保留补充提示 | 1.1 | 空资料摘要断言 | 已覆盖 |
| 会后阅读页只显示会议资料摘要 / 窄窗同样只显示摘要 | 窄窗不恢复内联表单 | 1.1 | 880×580；VIS-06 | 已覆盖 |
| 点击摘要打开资料编辑弹窗 / 打开已有资料 | 摘要打开弹窗 | 1.1 | 弹窗字段断言；VIS-03、VIS-04、VIS-07 | 已覆盖 |
| 点击摘要打开资料编辑弹窗 / 有标记时列出标记 | 弹窗列出标记 | 1.1 | 标记列表断言 | 已覆盖 |
| 点击摘要打开资料编辑弹窗 / 保存成功后更新摘要 | 关闭前保存 | 1.1 | 保存后摘要；VIS-05 | 已覆盖 |
| 未保存或保存失败时自动打开资料弹窗 / 未保存笔记自动打开 | show_materials 自动打开 | 2.1 | 未保存自动打开测试 | 已覆盖 |
| 未保存或保存失败时自动打开资料弹窗 / 保存失败保留输入 | 失败保持打开 | 2.1 | 保存失败测试 | 已覆盖 |
| 弹窗内标记可跳到文字稿 / 点击标记定位原话 | 先保存再跳转并关闭 | 3.1 | 标记跳转测试 | 已覆盖 |
| 资料保存失败阻止离开和生成 / 离开前保存失败 | try_leave 失败拦截 | 2.1 | 切会失败测试 | 已覆盖 |
| 资料保存失败阻止离开和生成 / 生成前保存失败 | flush_all_drafts 失败阻止生成 | 2.1 | 生成前刷新失败测试 | 已覆盖 |
| 资料内容继续用于纪要和导出 / 生成纪要仍读取已保存资料 | 不改提示词读取 | 4.1 | 生成中资料更新提示回归 | 已覆盖 |
| 资料内容继续用于纪要和导出 / 完整导出仍包含资料 | 不改 supplements_markdown | 4.1 | 导出回归 | 已覆盖 |
| 会中资料入口保持不变 / 会议进行中仍在右侧记录 | 会中不打开会后弹窗 | 4.1 | 会中笔记与弹窗断言 | 已覆盖 |

### 技术决策就绪度

- 对齐完整性扫描：已检查入口与前置、正常编辑保存、空资料、未保存与失败、离开/切会/生成前刷新、窄窗、标记跳转、导出与纪要输入、会中入口、主题切换、测试打开方式。证据解决项：保存函数继续读页面属性；现有对话框测试用 `show()`；会中笔记控件是 `_user_notes`。不适用项：数据迁移、远端授权、支付权限。剩余阻塞：无。
- Agent 自主决定及依据：D5 迁入弹窗并保留属性名，避免双份草稿；D6 模态 `show()`，避免自动打开卡住刷新；D7 标记跳转前先保存；D8 仅已结束会议打开弹窗。
- 用户决定及记录：D1–D4 已在规格闸门批准。
- 回 Frame 的事项及状态：无。
- 剩余待决阻塞项：无

### 代码事实新鲜度

- 分支/提交：`zyjhandsome/seapen` / `b4df1cc5b503d33a53d81b787f8a6933247faf8b`
- 变基/重构检查：规格批准后 HEAD 未变；Memory 索引 2026-12-20T14:08:13Z，目标路径 coverage 无记录问题
- 缺失/改名路径：无。`_MeetingMaterialsDialog` 为计划新增符号

### 并行安全

- 独立任务组：无。四项任务共享会议页资料控件和弹窗状态
- 共享文件/状态：`meeting_page.py`、`meeting_workspace_chrome.py`、`meeting_dialogs.py`、资料相关测试
- 所有权：同一实施会话顺序执行
- 集成顺序：1.1 → 2.1 → 3.1 → 4.1
- **其他 active changes 路径重叠（G8）：** 无。`openspec list --json` 仅有 `meeting-materials-editor`

### 工件门禁

- G1：通过。唯一状态源为本 change；仓库根无 `brief.md`、`workflow-state.yaml` 或平行 `tasks.md`
- G2：通过。每条任务含真实路径或符号
- G3：通过。每条任务含验证命令和预期结果
- G5：规格闸门已记录批准人、时间和修订。实现闸门待本次询问；批准前不得实施
- G8：通过。无其他 active change
- 视觉：`visual=required`。基线为 `n/a（spec_assertion）`，不安排改前截图。VIS-01 至 VIS-07 均映射到任务 1.1。本变更不改共享或全局样式。G9 报告路径为 `openspec/changes/meeting-materials-editor/visual/report.md`

### 后端结构验证

- 命令/工具：`openspec validate "meeting-materials-editor" --type change --json`；`node delivery-execute-verify/scripts/validate_delivery_change.mjs openspec/changes/meeting-materials-editor`
- 结果：`valid: true`，`issues: []`；delivery change checks passed

### 闸门记录

见 `proposal.md`「状态源与工件位置」的闸门记录块。实现批准尚未写入。
