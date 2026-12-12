## Purpose

会议文字稿中的人物归属必须让用户能够核对并可靠保存。本能力约束单段确认、撤销范围、永久合并后的姓名、中断录音的按轨补回、重叠发言的待核对标记，以及开始会议和无录音时的说明。

## ADDED Requirements

### Requirement: Segment commit saves the selected speaker

单段归属的提交 MUST 保存对话框当前选中的结果，包括保持原人物、改到其他已有人物、新增人物或恢复待确认。当前选择与已保存人物不同时，系统 MUST NOT 提供一个仍会锁定原编号并清除待核对标记的提交。提交成功后，该段的人物编号、锁定状态和待核对标记 MUST 与这次选择一致，状态说明 MUST 描述同一个结果。取消 MUST 不改该段。

#### Scenario: Choosing another speaker commits that speaker

- **GIVEN** 一段当前是未锁定的说话人 1，并带有待核对标记
- **WHEN** 用户在对话框中改选说话人 2 并提交
- **THEN** 该段保存为已锁定的说话人 2
- **AND** 待核对标记被清除
- **AND** 状态说明表示这段已改为说话人 2

#### Scenario: Confirming the same speaker only locks it

- **GIVEN** 一段当前是未锁定的说话人 1，并带有待核对标记
- **WHEN** 用户保持说话人 1 并提交
- **THEN** 人物编号仍是 1 且变为已锁定
- **AND** 待核对标记被清除
- **AND** 状态说明表示确认的是说话人 1，而不是改成了别人

#### Scenario: Cancel leaves the segment unchanged

- **WHEN** 用户改了对话框中的选择后取消
- **THEN** 人物编号、锁定状态和待核对标记都与打开对话框之前相同

### Requirement: Speaker undo applies only to the visible meeting

撤销最近一次人物更正 MUST 只写回产生该次更正、且当前正在查看的会议。当前查看的是另一场会议、一场新会议，或原会议已删除时，撤销 MUST NOT 修改任何会议。回到原会议时，只有这次更正仍是该段的最新状态，撤销才 MUST 恢复原来的编号、锁定和待核对标记。

#### Scenario: Undo is unavailable after switching meetings

- **GIVEN** 会议甲的一段刚从说话人 1 改为说话人 2
- **WHEN** 用户转去查看会议乙并触发撤销
- **THEN** 会议甲仍是已锁定的说话人 2
- **AND** 会议乙的各段不变

#### Scenario: Undo works after returning to the same meeting

- **GIVEN** 当前仍在查看刚才更正过的会议，且该段没有更新的人物修改
- **WHEN** 用户撤销这次更正
- **THEN** 该段回到更正前的编号、锁定状态和待核对标记
- **AND** 其他会议不变

### Requirement: Speaker merge stores the confirmed name

永久合并前，确认说明 MUST 展示合并后的最终姓名，以及将要移动的发言段数。用户确认后，保留下来的那一组 MUST 使用确认说明中的姓名，成功状态 MUST 回读该已保存姓名。来源组原先的手工名 MUST NOT 覆盖用户刚刚确认的另一个姓名。

#### Scenario: Manual source name does not replace the confirmed name

- **GIVEN** 说话人 1 的手工名是「主持人」，说话人 2 当前显示「李四」
- **WHEN** 用户确认把说话人 1 并入「李四」
- **THEN** 原来属于这两组的发言都归到保留组
- **AND** 保留组的显示名是「李四」
- **AND** 成功状态也写「李四」
- **AND** 重新打开会议后显示名仍是「李四」

#### Scenario: Decline leaves both speakers unchanged

- **WHEN** 用户在合并确认时取消
- **THEN** 两组的发言归属和显示名都不变

### Requirement: Mixed-track backfill keeps each track

把中断会议的缓存录音补回文字稿时，系统 MUST 按录音、音轨和时间区间判断重复。先补一条音轨 MUST NOT 仅因时间重叠就丢掉另一条音轨中的未保存发言。同一音轨的重复补回 MUST NOT 再插入已有内容。新补回的段落 MUST 保存为待确认，完成说明 MUST 报告新增段数，并 MUST 说明这些段落的人物仍需核对。没有新内容时才可以说明原会议已经包含最新内容。

#### Scenario: Either track order keeps both speeches

- **GIVEN** 麦克风轨和电脑声轨各有一段时间重叠、文字不同的未保存发言
- **WHEN** 用户先补其中任意一条，再补另一条
- **THEN** 两段文字都在会议中
- **AND** 两段的人物都是待确认
- **AND** 完成说明没有把后补的那条说成已经包含

#### Scenario: Repeating one track adds nothing

- **WHEN** 同一条音轨的同一时间区间被再次补回
- **THEN** 会议不新增重复段落
- **AND** 说明表示没有新的未保存内容

### Requirement: Live overlap uses the import review cue

会议转写遇到与文件导入相同的重叠发言时，MUST 把该段标为不可学习，并 MUST 带上文字稿会显示为待核对的标记。系统 MUST NOT 把这段重叠发言用于自动命名或确定责任人。清晰的单人对照 MUST NOT 被标成重叠。本要求不要求把同时说话的两个人拆成两份完整文字。

#### Scenario: The same overlap is flagged in a meeting and in a file

- **GIVEN** 一段已知含双人重叠的音频
- **WHEN** 它分别经文件导入和会议转写路径处理
- **THEN** 两条路径都留下待核对标记
- **AND** 两条路径都把该段标为不可学习

#### Scenario: A clear single speaker is not flagged as overlap

- **WHEN** 一段只有一个清晰说话人的对照音频走会议转写路径
- **THEN** 该段不带重叠待核对标记

### Requirement: Missing recording does not ask for replay

一段仍需核对人物，且这场会议没有可回放录音时，提示 MUST NOT 写「请回听核对」。提示 MUST 说明归属仍待核对，并且本场未保存录音。已有可回放录音时，系统 MUST 继续提供回听入口。

#### Scenario: Ended meeting without saved audio

- **GIVEN** 一段带待核对标记，且会议没有可播放录音
- **WHEN** 文字稿渲染这段
- **THEN** 可见提示包含「归属待核对」和「本场未保存录音」
- **AND** 可见提示不包含「请回听核对」

#### Scenario: Imported audio keeps replay

- **GIVEN** 一段带待核对标记，且会议有可播放的原音频
- **WHEN** 文字稿渲染这段
- **THEN** 用户可以跳到这段回听

### Requirement: Start card states automatic speaker separation

开始会议时，系统 MUST 在音源说明中写明本场会自动区分发言人，姓名仍需核对。选择电脑声时 MUST 说明记录的是电脑播放声；选择麦克风时 MUST 说明记录的是麦克风；选择混合时 MUST 说明两者都会采集。缺少人物识别模型时，说明 MUST 写出实际降级，而不是仍承诺完整的自动区分。

#### Scenario: Mixed source explains both inputs

- **WHEN** 用户在开始卡片选择麦克风加电脑声音，且人物识别模型可用
- **THEN** 说明写明本场自动区分发言人
- **AND** 说明写明同时采集麦克风和电脑声
- **AND** 说明写明姓名需要核对

#### Scenario: Missing speaker model is named

- **WHEN** 开始卡片所依赖的人物识别模型不可用
- **THEN** 说明写出因此不能按完整方式自动区分
- **AND** 说明不把该场描述成人物识别已就绪

### Requirement: Drain status stays unfinished while audio remains

结束采集后，只要还有未识别的会议语音，现场状态 MUST 继续表示正在整理，并在剩余段数已知时显示该段数。系统 MUST NOT 仅因播放已结束就把会议显示为整理完成。本要求不新增自动丢弃剩余语音的时限；已有的跳过入口保持由用户确认。

#### Scenario: Remaining segments stay visible

- **GIVEN** 用户已结束采集，队列里仍有未识别语音
- **WHEN** 现场状态刷新
- **THEN** 状态表示仍在整理文字稿
- **AND** 状态包含剩余段数
- **AND** 会议不显示为已完成

#### Scenario: Skip still requires confirmation

- **WHEN** 剩余语音已经等待到现有的跳过入口出现
- **THEN** 系统不自行丢弃这些语音
- **AND** 只有用户确认跳过后才停止处理剩余队列
