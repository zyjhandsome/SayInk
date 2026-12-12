# Design

## Context

见 `proposal.md` 的 Why。当前单段对话框把「确认归属」和「应用更正」分成两个动作；撤销载荷不看当前会议；合并显示名优先保留来源手工名；补回用整场最后结束时间截断；会议转写没有导入那次额外的重叠复核。本设计只决定这些行为的落点，不改表结构，也不改声纹聚类。

## Goals / Non-Goals

**Goals:**

- 一次提交保存对话框当前选择，并让状态说明与保存结果一致。
- 撤销只写当前可见会议，且只在该段仍是这次更正的结果时生效。
- 合并保存确认框里的姓名，成功说明回读数据库。
- 麦克风轨和电脑声轨按各自音轨补回；无音轨的整段缓存仍按现有「只补尾部」行为。
- 会议转写复用导入的重叠复核，不新开录音保存。
- 没有可回放录音时不写「请回听核对」；开始卡片说明自动分人和音源。

**Non-Goals:**

- 不调整检测器内部的 `should_guard` 条件，避免改变现有切段行为。
- 不实现整组撤销、按光标拆段、来源标签、历史导出或英文姓名大小写。
- 不给收尾新增超时，也不改已有「剩余 N 段」文案，除非现有回归失败。

## Decisions

### 单段只留一个提交

`_SegmentSpeakerDialog` 去掉并列的「确认归属」。主按钮文案随下拉框变化：未换人时为「确认归属为…」，换人时为「改为…」，待确认为「恢复待确认」，新增为「新增说话人」。同一个回调读取当前 `currentData()`。选择与原编号相同且原编号大于 0 时，走现有 `confirm_segment_speaker_lock`，从而锁定并清除待核对；不能再走「选择未变就直接关闭、不锁定」的早退。选择变化时走现有 `correct_segment_speaker`。状态说明必须点名这次保存的结果。

未采用「选人变化时禁用确认按钮」：两个按钮的文案仍然会让人以为点哪一个都是在提交当前选择。

### 撤销绑定可见会议和更正后的状态

撤销载荷增加更正之后的编号、锁定和待核对标记。详情页和会中页刷新时，只有载荷里的会议等于当前可见会议才显示按钮。执行前再读该段：会议不符，或当前状态已经不是更正后的状态，则不写库并撤下按钮。

### 合并姓名由确认框传入

`merge_speakers` 增加调用方传入的确认姓名。该字符串成为保留组的 `display_name`。来源组的手工名不再参与覆盖。确认框在现有「不能自动拆开」之外写上将移动的段数。成功状态回读保存后的 `label`，不用用户输入的原文直接拼提示。取消路径不调用合并。

### 补回按音轨截断，整段缓存保持原样

`_backfill_cutoff` 对 `microphone` / `system` 只拿 `speaker_route` 相同的已有段落计算最后结束时间。`track` 不是这两条时，继续用全部已有段落，以保住 `test_meeting_8b_audio_recovery_backfill_appends_only_tail_to_interrupted_meeting` 的「只补尾部、再次补回为 0」。新行仍写 `speaker_id = 0`，并写入 `speaker_review = unlearnable`。有新增时，完成说明包含段数和「人物仍需核对」。没有新增时才使用「已包含最新内容」。不删除恢复缓存。

未采用「任何时间重叠都当重复」：那会继续把另一轨整段丢掉。

### 会议重叠复核复用导入的后处理

把 `media_import.py` 里「检测器返回后，若重叠则 `learnable=False` 且 `review=overlap`；检测失败则 `unlearnable`」抽成共享函数。`_begin_transcription` 仅在会议模式且存在 activity guard 时，用该函数包装 `SpeakerTurnDetector`。持续转写不包。检测器内部的按需复核保持不动。不把音频写盘，也不因此打开会议录音保存。

### 待核对文案看能不能回放

`_review_badge_html` 增加是否已有可保存录音的参数。能跳转回听时维持「请回听核对」链接。不能回听且本场未保存录音时写「归属待核对 · 本场未保存录音」。会中且录音保存开着时只写「归属待核对」，避免把正在保存的会议说成未保存。详情页用现有 `has_audio`；会中页用 `meeting.save_audio`。

### 开始卡片用现有音源和模型状态

`update_card_notes` 按当前音源追加一句：自动区分发言人、录的是麦克风、电脑声还是两者，以及姓名需要核对。人物模型不可用时改为说明不能按完整方式自动区分，复用现有辅助模型缺失判断，不新做探测。

## Risks / Trade-offs

- [只剩一个按钮，原来点「应用更正」的习惯改变] → 按钮文案直接写出将保存的姓名，测试覆盖四种选择。
- [只按音轨截断时，旧段落没有 route、新补回却有 route，可能重复插入] → 仅 mic/system 使用音轨过滤；无 route 的整段缓存仍用全局时间。不同文字的另一轨允许并存，这是本需求要的结果。
- [会议多一次重叠检测，增加收尾耗时] → 只对已经在做 turn detection 的会议片段调用现成 guard，不增加队列轮次，也不把 160 秒现象当成超时去改。
- [合并改名影响整组] → 确认框写明最终姓名和段数；取消不写。本轮仍不做整组撤销。

## Migration Plan

没有表结构或配置迁移。已保存的编号、锁定和姓名保持不动，只影响本次发布后的新操作。回滚是撤掉本变更的代码；不需要回填旧会议。补回仍只追加文字，不删除缓存音频。

## Open Questions

无。重叠挂载点、补回过滤和按钮形态都落在已批准的可观察行为内，且可以单独用测试撤销。

---

# 会议人物归属纠错安全：技术实施计划

## 已批准目标与约束

- 目标：纠正、确认、撤销和合并的保存结果与界面选择一致；双轨补回不互相吞掉；会议重叠发言与导入一样待核对。
- 非目标：声纹参数、拆段、整组撤销、历史导出、英文姓名、默认录音开关、160 秒收尾的根因修改。
- 风险/闸门：`high`。规格闸门已由用户于 2026-12-12T16:07:09Z 批准，绑定 `sha256:88812b237d1aff6f7c00e7e241c9c6bb3c0e20bdf9f7eb83aa5091f2256e1f61`（设计写完后工件修订会变，实现闸门必须绑定写完后的修订）。

## 已刷新代码事实

| 结论 | 证据 | 新鲜度 |
|---|---|---|
| 确认、撤销、合并、补回符号仍在简报所列位置 | Memory `search_graph`：`confirm_segment_speaker_lock`、`undo_speaker_correction`、`merge_speakers`、`_backfill_cutoff` | 本阶段查询，仓库头 `a4a73ad` |
| 单轨补回只追加尾部，再次补回为 0 | `tests/test_opt_meeting_ui.py` `test_meeting_8b_audio_recovery_backfill_appends_only_tail_to_interrupted_meeting` | 本阶段阅读 |
| 无录音时 `seek_ms` 为空，文案仍是请回听 | `sayink/ui/meeting_views.py` `build_transcript_html` 约 341 行调用 `_review_badge_html` | 本阶段阅读 |
| 收尾剩余段数已有回归 | `tests/test_opt_meeting_ui.py` 断言「剩余 3 段」 | 本阶段检索 |
| 没有第二份活跃 change | `openspec list --json` 仅本 change | 建档时为空，当前只此一份 |

## 技术决策清单

| ID | 待决事项 | 决策归属（Agent / 用户 / 回 Frame） | 实质影响 | 选项与建议 | 状态 | 最终结论与记录 |
|---|---|---|---|---|---|---|
| D1 | 一个按钮还是禁用第二按钮 | Agent | 不改变已批准的「提交等于当前选择」 | 一个按钮 | decided | 见 Decisions「单段只留一个提交」 |
| D2 | 撤销如何判断仍是最新更正 | Agent | 只收紧误写，不新增跨会议撤销 | 保存更正后的状态并在执行前比对 | decided | 见 Decisions「撤销绑定可见会议」 |
| D3 | 合并姓名从哪来 | Agent | 保存确认框中的姓名 | 调用参数传入，不用来源手工名覆盖 | decided | 见 Decisions「合并姓名由确认框传入」 |
| D4 | 补回如何区分音轨又不破坏单轨尾部 | Agent | mic/system 互不截断；无 route 缓存行为不变 | 仅两条具名音轨按 route 过滤 | decided | 见 Decisions「补回按音轨截断」 |
| D5 | 重叠复核放在检测器内部还是转写包装 | Agent | 验收同为待核对；不改切段 | 会议模式包装检测器，抽取导入后处理 | decided | 见 Decisions「会议重叠复核」 |
| D6 | 会中无播放器时怎么写待核对 | Agent | 不把正在保存的会议说成未保存 | 可回听、未保存、会中且在保存，三种文案 | decided | 见 Decisions「待核对文案」 |

无用户必决的技术项。澄清完整性扫描：持久化、取消、跨会议、部分补回、旧单轨兼容、不写音频，均由上述决策覆盖；部署和表迁移不适用。结论：无实质阻塞项。

## 方案比较

### 方案 A

- 方案形态：在现有确认、合并、补回和导入复核上补上「以当前选择和当前音轨为准」的判断。
- 收益：改动落在已有函数，旧会议数据不动。
- 成本/风险：对话框和补回各有一条必须保住的旧行为。
- 可逆性：撤代码即可。
- 验证方式：每个场景一条会失败的测试，外加现有单轨补回和收尾文案回归。

### 方案 B

- 方案形态：会末把整段音频留在内存里再做重叠复核，并为合并做整组撤销。
- 收益：可以在收尾时重算。
- 成本/风险：未保存录音的会议得额外留音频；整组撤销改变「不能自动拆开」。
- 可逆性：撤销栈要迁移，超出本轮规格。
- 验证方式：需要新的会末缓冲测试。

## 最终决策

- 选定方案：方案 A。
- 选择理由：规格要求的是保存结果和待核对标记，导入路径已经有重叠后处理，不需要新的音频保留。
- 未选方案及原因：方案 B 会碰到明确延期的整组撤销，也会碰到「不打开录音保存」。
- 决策来源 / 批准记录：D1–D6 为 Agent 在规格内的决定。规格范围由用户批准。

## 集成方式与数据流/控制流

对话框选择进入 `MeetingLiveController` 的一次提交，再进入 `MeetingController.correct_segment_speaker` 或 `confirm_segment_speaker_lock`，最后写 `history`。撤销从页面可见会议 ID 出发，比对载荷后调用 `revert_segment_speaker`。合并从命名对话框的确认姓名进入 `merge_speakers`，再写 `meeting_speakers.display_name`。补回从恢复项的 `track` 得到 route，只和同 route 的段落比时间，然后插入待确认行。会议转写在 `transcribe_final` 之前包装检测器；包装结果沿现有 `speaker_learnable` / `review` 进入段落。

## 接口与状态模型

- 撤销载荷：会议 ID、序号、更正前状态、更正后状态。不新增数据库列。
- `merge_speakers(..., confirmed_name: str)`：确认姓名非空时作为保留组显示名。
- 补回新行：`speaker_id=0`，`speaker_review=unlearnable`，`speaker_route` 仍按音轨写。
- 重叠后处理：有重叠区间则 `learnable=False`、`review=overlap`；分析失败则 `review=unlearnable`。

## 失败处理与可观测性

- 提交或撤销写库失败时，对话框或状态说明报告未保存，段落保持原样。
- 撤销条件不符时不写库。
- 合并取消不写库。
- 补回没有新行时明确说没有新内容，不说另一轨已被包含。
- 重叠分析失败时标不可学习，不中断转写。
- 收尾仍用现有剩余段数和跳过确认，不新增日志通道。

## 兼容、迁移与回滚

- 兼容：旧段落不批量改写。无 route 的恢复缓存继续按整场时间去重。
- 迁移：无。
- 回滚：恢复本变更前的代码。已在新版本里点过的确认或合并会留在库里，回滚不会自动拆开；这与现在的「不能自动拆开」相同。补回的待确认行回滚后仍是普通段落，不会被删除。

## 安全与性能

- 安全：撤销不得写非当前会议。重叠复核不得把音频另存，也不得打开录音保存。补回不得删除缓存。本变更不新增导出，也不把声纹写入新位置。
- 性能：会议片段多一次已加载 guard 的重叠检查。不增加识别队列，不设新超时。

## 验证策略

### 质量画像

| profile | requirement/acceptance | task | validation |
|---|---|---|---|
| functional | 选择、撤销、合并、补回、重叠、文案 | 任务 1–6 | 各任务的 pytest |
| visual | not_required | 无 | 不测像素 |
| accessibility | not_required | 无 | 无 |
| performance | not_required | 任务 6 只锁现有剩余段数文案 | 现有收尾断言 |
| compatibility | 旧单轨补回和旧会议列 | 任务 4 | 现有 8b 测试仍通过 |

### Visual validation matrix（visual=required 时）

不适用。`quality_profiles.visual=not_required`，没有布局、颜色或新界面场景。

## 需求追溯

| 需求/场景 | 设计要素 | 任务 | 验证 |
|---|---|---|---|
| Segment commit saves the selected speaker / Choosing another speaker commits that speaker | 单段一个提交 | 任务 1 | `tests/test_meeting_live_speakers.py` |
| Segment commit saves the selected speaker / Confirming the same speaker only locks it | 同编号走锁定 | 任务 1 | 同上 |
| Segment commit saves the selected speaker / Cancel leaves the segment unchanged | 取消不写 | 任务 1 | 同上 |
| Speaker undo applies only to the visible meeting / Undo is unavailable after switching meetings | 可见会议比对 | 任务 2 | `tests/test_meeting_live_speakers.py` |
| Speaker undo applies only to the visible meeting / Undo works after returning to the same meeting | 更正后状态比对 | 任务 2 | 同上 |
| Speaker merge stores the confirmed name / Manual source name does not replace the confirmed name | `confirmed_name` | 任务 3 | `tests/test_audit_meeting_data.py` |
| Speaker merge stores the confirmed name / Decline leaves both speakers unchanged | 取消不调用合并 | 任务 3 | 同上 |
| Mixed-track backfill keeps each track / Either track order keeps both speeches | 按 route 截断 | 任务 4 | `tests/test_opt_meeting_ui.py` |
| Mixed-track backfill keeps each track / Repeating one track adds nothing | 同轨再次为 0 | 任务 4 | 同上 |
| Live overlap uses the import review cue / The same overlap is flagged in a meeting and in a file | 共享后处理 | 任务 5 | `tests/test_media_import.py` |
| Live overlap uses the import review cue / A clear single speaker is not flagged as overlap | 无重叠不标记 | 任务 5 | 同上 |
| Missing recording does not ask for replay / Ended meeting without saved audio | 文案参数 | 任务 6 | `tests/test_meeting_reliability.py` |
| Missing recording does not ask for replay / Imported audio keeps replay | 有音频仍是链接 | 任务 6 | 同上 |
| Start card states automatic speaker separation / Mixed source explains both inputs | 开始卡片备注 | 任务 6 | `tests/test_meeting_session.py` |
| Start card states automatic speaker separation / Missing speaker model is named | 模型缺失备注 | 任务 6 | 同上 |
| Drain status stays unfinished while audio remains / Remaining segments stay visible | 不改现有文案 | 任务 6 | `tests/test_opt_meeting_ui.py` |
| Drain status stays unfinished while audio remains / Skip still requires confirmation | 现有跳过确认 | 任务 6 | 同上 |

## 已知风险与非目标

见 Risks 与 Non-Goals。真人数小时会议和 160 秒收尾根因不在本轮验证里。

## 实现闸门内部核对

- design：本文件已写明 D1–D6、回滚和不改表。
- tasks：`tasks.md` 六条纵向任务，均有路径、测试和预期。
- rollback：撤代码；无迁移；不删除已写入的段落。
- security：撤销限制在当前会议；不新存音频；不删恢复缓存。
- validation：任务命令加最终汇总 pytest；现有单轨补回和剩余段数回归必须仍通过。

## 就绪审查

- G1：唯一状态源是 `openspec/changes/meeting-speaker-correction-safety`。无平行 brief 或第二份 tasks。通过。
- G2：任务均写明文件和符号。通过。
- G3：每条任务有 pytest 命令和预期。通过。
- G5：规格闸门已有批准人和时间。实现闸门尚未批准，所以还不能改产品代码；这不是设计缺陷。
- G8：活跃 change 只有本项，允许路径不与其他 change 重叠。通过。
- 阻塞项：无。
- 警告项：无。
- 建议项：实施时按任务顺序单线修改，因为任务 1、2、6 都会碰到 `meeting_live_controller.py`。
