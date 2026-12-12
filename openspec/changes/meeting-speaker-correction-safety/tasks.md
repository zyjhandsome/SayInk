# 会议人物归属纠错安全：实施任务清单

## 执行规则

- 权威状态源：`openspec/changes/meeting-speaker-correction-safety`
- 风险/闸门：`high`；规格闸门已批准；实现闸门通过后才能改 `sayink/` 与 `tests/`
- 禁止范围：`sayink/version.py`；声纹模型与聚类阈值；用户真实会议数据库和配置；默认打开会议录音保存；整组撤销；按光标拆段
- 必须执行的最终验证：见最终验证表

## 任务

- [x] 任务 1：单段提交保存当前选择
  - 对应需求/场景：Segment commit saves the selected speaker / Choosing another speaker commits that speaker；Segment commit saves the selected speaker / Confirming the same speaker only locks it；Segment commit saves the selected speaker / Cancel leaves the segment unchanged
  - 前置依赖：无
  - 目标文件/符号：`sayink/ui/meeting_dialogs.py` `_SegmentSpeakerDialog`；`sayink/ui/meeting_live_controller.py` `_confirm_segment_speaker`、`prompt_segment_speaker`
  - 允许修改：上述符号及 `tests/test_meeting_live_speakers.py`
  - 禁止修改：合并、补回、重叠检测、`sayink/version.py`
  - 实施步骤：先写失败测试，证明改选他人后的提交会锁定原编号；再改成一个随选择变化的提交，同编号走锁定，取消不写库，状态说明与结果一致
  - 失败测试或已批准替代验证：先新增测试并看到它因当前两个按钮的行为失败，再改产品代码
  - 验证命令/动作：`python -m pytest tests/test_meeting_live_speakers.py -q --tb=short`
  - 预期结果：退出码 0，其中当前选择被保存、同编号只锁定、取消不写库的用例通过
  - 质量层/证据：functional；断言段落编号、锁定、待核对标记和状态说明
  - 迁移/回滚：无迁移；回滚即恢复两个按钮的旧代码
  - 完成定义：三种场景的断言为绿，且没有第二个会锁定原编号的按钮
  - 负责人/冲突说明：与任务 2、任务 6 共用 `meeting_live_controller.py`，顺序执行，不并行

- [x] 任务 2：撤销不改其他会议
  - 对应需求/场景：Speaker undo applies only to the visible meeting / Undo is unavailable after switching meetings；Speaker undo applies only to the visible meeting / Undo works after returning to the same meeting
  - 前置依赖：任务 1
  - 目标文件/符号：`sayink/ui/meeting_live_controller.py` `remember_speaker_undo`、`undo_speaker_correction`；`sayink/ui/meeting_page.py` 详情刷新处对撤销按钮的同步
  - 允许修改：上述符号及 `tests/test_meeting_live_speakers.py`
  - 禁止修改：合并姓名规则、补回、`sayink/version.py`
  - 实施步骤：测试先证明查看会议乙时触发撤销会改会议甲；再让按钮和执行都核对可见会议，并在段落已不再是这次更正结果时拒绝写入
  - 失败测试或已批准替代验证：先看到跨会议撤销测试失败，再改判断
  - 验证命令/动作：`python -m pytest tests/test_meeting_live_speakers.py -q --tb=short`
  - 预期结果：退出码 0；切到另一场会议后原会议不变，回到原会议且状态未再变时可以撤销
  - 质量层/证据：functional；断言两场会议的编号、锁定和待核对标记
  - 迁移/回滚：只存在内存中的撤销载荷，无迁移
  - 完成定义：两个场景为绿，非当前会议没有数据库写入
  - 负责人/冲突说明：接在任务 1 之后，仍不与其他任务并行

- [x] 任务 3：合并保存确认框中的姓名
  - 对应需求/场景：Speaker merge stores the confirmed name / Manual source name does not replace the confirmed name；Speaker merge stores the confirmed name / Decline leaves both speakers unchanged
  - 前置依赖：无
  - 目标文件/符号：`sayink/meeting_session.py` `merge_speakers`；`sayink/ui/meeting_page.py` `_confirm_speaker_merge`、`_rename_speaker`
  - 允许修改：上述符号及 `tests/test_audit_meeting_data.py`
  - 禁止修改：单段撤销、补回、`sayink/version.py`
  - 实施步骤：测试先复现「主持人」手工名覆盖已确认的「李四」；再把确认姓名传入合并，确认框写明段数，成功说明回读保存后的姓名；取消不写
  - 失败测试或已批准替代验证：先看到姓名断言失败，再改合并参数
  - 验证命令/动作：`python -m pytest tests/test_audit_meeting_data.py -q --tb=short -k "merge or confirmed_name"`
  - 预期结果：退出码 0；保留组显示名与成功说明都是确认框中的姓名，取消后两组不变
  - 质量层/证据：functional；重开读取 `display_name`
  - 迁移/回滚：不改已合并的旧会议；回滚后新的合并会恢复旧的姓名优先级
  - 完成定义：确认与取消两个场景为绿，现有合并测试仍通过
  - 负责人/冲突说明：与任务 2 都可能改 `meeting_page.py`，排在任务 2 之后

- [x] 任务 4：双轨补回按音轨去重
  - 对应需求/场景：Mixed-track backfill keeps each track / Either track order keeps both speeches；Mixed-track backfill keeps each track / Repeating one track adds nothing
  - 前置依赖：无
  - 目标文件/符号：`sayink/ui/audio_recovery_dialog.py` `_backfill_cutoff`、`_commit_backfill_segments`
  - 允许修改：上述符号及 `tests/test_opt_meeting_ui.py`
  - 禁止修改：识别模型、会议录音默认开关、`sayink/version.py`
  - 实施步骤：测试先证明先补系统轨会让麦克风轨被报为已包含；再只让 microphone/system 与同 route 段落比时间。无 route 的整段缓存保持只补尾部。新行保持待确认，完成说明写明人物仍需核对
  - 失败测试或已批准替代验证：先看到第二轨段数为 0 的测试失败，再改截断
  - 验证命令/动作：`python -m pytest tests/test_opt_meeting_ui.py::test_meeting_8b_audio_recovery_backfill_appends_only_tail_to_interrupted_meeting tests/test_opt_meeting_ui.py -q --tb=short -k "backfill"`
  - 预期结果：退出码 0；两种补回顺序都留下两段待确认文字，同轨再次补回为 0，原单轨尾部测试仍是追加 2 段再补为 0
  - 质量层/证据：functional 与 compatibility；断言段落文字、`speaker_id`、状态说明
  - 迁移/回滚：不删除缓存；回滚后跨轨截断会恢复
  - 完成定义：新场景和现有 8b 测试都为绿
  - 负责人/冲突说明：文件独立，但本轮仍顺序执行

- [x] 任务 5：会议重叠与导入使用同一待核对结果
  - 对应需求/场景：Live overlap uses the import review cue / The same overlap is flagged in a meeting and in a file；Live overlap uses the import review cue / A clear single speaker is not flagged as overlap
  - 前置依赖：无
  - 目标文件/符号：`sayink/media_import.py` 导入重叠后处理；`sayink/app.py` `_begin_transcription`；新增或抽出的共享复核函数
  - 允许修改：上述符号及 `tests/test_media_import.py`
  - 禁止修改：`sayink/speaker_turns.py` 的 `should_guard` 切段条件；录音保存默认值；`sayink/version.py`
  - 实施步骤：测试用假的重叠证据证明会议包装和导入包装都标 `overlap` 且不可学习，清晰单人不标；分析失败时标 `unlearnable` 且不抛出。再把导入后处理抽成共享函数，只在会议模式包装检测器
  - 失败测试或已批准替代验证：先让会议包装测试因没有共享标记而失败，再接入包装
  - 验证命令/动作：`python -m pytest tests/test_media_import.py -q --tb=short -k "overlap"`
  - 预期结果：退出码 0；同一重叠证据在两条路径都是待核对且不可学习，清晰对照没有重叠标记
  - 质量层/证据：functional；不加载真实语音模型
  - 迁移/回滚：不写新列；回滚后会议路径不再做这层后处理
  - 完成定义：两个场景为绿，持续转写路径没有包上这层复核
  - 负责人/冲突说明：文件与任务 1–4 不重叠，仍顺序执行

- [x] 任务 6：无录音提示和开始卡片说明
  - 对应需求/场景：Missing recording does not ask for replay / Ended meeting without saved audio；Missing recording does not ask for replay / Imported audio keeps replay；Start card states automatic speaker separation / Mixed source explains both inputs；Start card states automatic speaker separation / Missing speaker model is named；Drain status stays unfinished while audio remains / Remaining segments stay visible；Drain status stays unfinished while audio remains / Skip still requires confirmation
  - 前置依赖：任务 2
  - 目标文件/符号：`sayink/ui/meeting_views.py` `_review_badge_html`；`sayink/ui/meeting_live_controller.py` `update_card_notes`、`sync_live_state`
  - 允许修改：上述符号、`sayink/ui/meeting_page.py` 里传给文字稿的录音状态，以及 `tests/test_meeting_reliability.py`、`tests/test_meeting_session.py`
  - 禁止修改：收尾超时、跳过确认的现有流程、`sayink/version.py`
  - 实施步骤：为无录音、有录音和开始卡片补测试。无录音时不得出现「请回听核对」。有录音时保留回听链接。混合音源且模型可用时说明自动分人和两路采集。模型缺失时不得声称区分已就绪。收尾只显示剩余段数时不得发出跳过信号；已有「剩余 3 段」回归失败时才改 `sync_live_state`
  - 失败测试或已批准替代验证：无录音文案测试应先失败；收尾回归若已通过则不改生产代码
  - 验证命令/动作：`python -m pytest tests/test_meeting_reliability.py tests/test_meeting_session.py tests/test_opt_meeting_ui.py::test_meeting_7_draining_amber_dot_and_accessible_name_with_remaining_count -q --tb=short`
  - 预期结果：退出码 0；无录音提示含「归属待核对」和「本场未保存录音」，有录音仍可回听，开始卡片符合音源和模型状态，剩余段数文案仍在
  - 质量层/证据：functional 与 compatibility
  - 迁移/回滚：只改显示文案，无迁移
  - 完成定义：四个文案场景为绿，现有剩余段数断言仍为绿
  - 负责人/冲突说明：排在任务 2 之后，因为共用会议控制器

## 集成顺序

顺序执行：任务 1 → 任务 2 → 任务 3 → 任务 4 → 任务 5 → 任务 6。任务 4 和任务 5 的文件虽不重叠，本轮仍不并行，避免同时改测试环境。全部完成后跑最终验证表。

## 最终验证

| 命令/动作 | 覆盖范围 | 预期结果 |
|---|---|---|
| `python -m pytest tests/test_meeting_live_speakers.py tests/test_audit_meeting_data.py tests/test_opt_meeting_ui.py tests/test_media_import.py tests/test_meeting_reliability.py tests/test_meeting_session.py -q --tb=line` | 六个任务的模块回归 | 退出码 0 |
