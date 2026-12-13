## Purpose

会后对发言人姓名和归属的判断必须在文字稿、确认框、纪要、复制和导出中一致。不确定或已经改过的归属不能在外发内容里写成确定负责人。

## ADDED Requirements

### Requirement: Reported introductions and examples do not name the reader

系统 MUST 只把明确的本人自报当作自动姓名。代读他人介绍，以及「举个例子」这类举例，MUST NOT 为朗读者自动命名。明确的「我叫」或「我是」本人自报 MUST 仍可自动命名。「他说」之后的转述 MUST 继续跳过。

#### Scenario: Reading someone else's introduction does not name the reader

- **WHEN** 一组发言的第一段是「我读一下他的自我介绍，我叫张三。」
- **THEN** 该组不会自动命名为张三

#### Scenario: An example introduction does not name the speaker

- **WHEN** 一段发言是「举个例子，我叫张三。」
- **THEN** 该段不会自动命名为张三

#### Scenario: A direct self introduction still names the speaker

- **WHEN** 一段发言是「我做个自我介绍，我叫张三。」
- **THEN** 该组自动命名为张三

### Requirement: English self introductions accept lowercase

英文引导词 MUST 不区分大小写。名字按词界截取，MUST NOT 把后半句吞进姓名。全小写的单个名字 MUST 能成为该组的自动姓名。

#### Scenario: Lowercase my name is still recognized

- **WHEN** 转写是「my name is alice i will prepare the notes」
- **THEN** 自动姓名是 Alice
- **AND** 姓名不包含 i will

### Requirement: Edited self introductions refresh the suggested name

保存一段可能改变自报姓名的文字后，系统 MUST 立即重算未锁定的建议姓名。复制文字稿和确认框的默认值 MUST 使用重算后的姓名。已经手动锁定的姓名 MUST 保持不变，并 MUST 提示自报与锁定姓名冲突。这类用字纠正 MUST NOT 建议写入全局自定义词汇。

#### Scenario: Changing 李明 to 李铭 updates the unlocked suggestion

- **GIVEN** 一组当前的建议姓名是李明，且尚未锁定
- **WHEN** 用户把「我叫李明」保存为「我叫李铭」
- **THEN** 该组的建议姓名变为李铭
- **AND** 不出现把这对姓名加入全局词汇的建议

#### Scenario: A locked name survives a conflicting introduction

- **GIVEN** 用户已把该组锁定为李明
- **WHEN** 自报文字变为「我叫李铭」
- **THEN** 显示姓名仍是李明
- **AND** 核对信息说明自报已是李铭

### Requirement: Uncertain attribution cannot become a certain owner

待办的来源时间若只对应带「归属待核对」或「归属已调整」的段落，且没有另一句清楚的指派，负责人 MUST 显示为待确认。文字稿中的待核对标记 MUST 保留。存在清楚、独立的指派原句时，负责人 MUST 可以保持确定姓名。

#### Scenario: An overlap quote does not assign a certain owner

- **GIVEN** 00:00:12 的「我负责提交报价」标为李明（归属待核对）
- **WHEN** 纪要把该时间的待办负责人写成李明
- **THEN** 渲染后的负责人是待确认
- **AND** 文字稿仍保留归属待核对

#### Scenario: A different assignment in the same sentence cannot confirm an owner

- **GIVEN** 提交报价的来源归属待核对，另一段说「李明负责收集材料，王芳负责提交报价」
- **WHEN** 模型将提交报价指派给李明
- **THEN** 该待办负责人仍为待确认，摘要中涉及该项的未核实归属也有提醒
- **AND** 否定指派、询问人选也不能作为明确指派

### Requirement: Stale minutes are marked before they leave the app

文字稿或归属相对生成纪要时发生变化后，复制纪要、导出纪要和导出完整会议记录 MUST 先提供「先核对」「重新生成」和「仍外发并标明待核对」。选择仍外发时，外发内容 MUST 包含待核对说明。只导出文字稿或字幕 MUST NOT 被这次核对拦截。全部恢复到生成当时的正文和归属后，过期提示 MUST 消失。手写纪要 MUST NOT 因这次核对被覆盖。

#### Scenario: Export after a segment move carries the review mark

- **GIVEN** 纪要里的待办负责人是李明，随后该句改派给王芳
- **WHEN** 用户选择仍导出完整会议记录
- **THEN** 导出文件包含待核对说明
- **AND** 文字稿中的该句是王芳

#### Scenario: Restoring the only correction clears the stale mark

- **GIVEN** 生成后只改了一段归属，纪要被标为需核对
- **WHEN** 用户撤销，使正文和归属回到生成时
- **THEN** 纪要不再标为需核对

#### Scenario: Batch regeneration protects edited notes and remote consent

- **WHEN** 批量导出遇到过期纪要，用户选择重新生成
- **THEN** 提交前必须完成适用的远端发送确认，未经明确同意的手写稿不可替换
- **AND** 用户取消时本批不提交任何任务

#### Scenario: Undo preserves unrelated edits in legacy meetings

- **GIVEN** 旧纪要没有生成快照，改派一句后又编辑了文字稿
- **WHEN** 用户撤销这次改派
- **THEN** 正文修改仍在，纪要仍标为需核对

#### Scenario: Full selection in the context menu respects review

- **WHEN** 用户全选过期纪要并在右键菜单点击复制
- **THEN** 显示与复制纪要相同的选择，取消不改变剪贴板，部分选区仍可直接复制

### Requirement: Speaker review status is visible before minutes

会议结束后，文字稿页和生成纪要前 MUST 显示已识别的组数、已有姓名数、待命名数和归属待核对段数。同一姓名出现在多组自报中时 MUST 说明因此保留编号。自动姓名保存失败时 MUST 说明文字稿已保存、姓名未保存，并提供不依赖生成纪要的重试。把含自报的一段改给别人并导致其他组姓名变化时，状态说明 MUST 列出受影响的组。

#### Scenario: The post-meeting summary counts unnamed and pending lines

- **GIVEN** 会后有 3 个发言组、2 个已有姓名、1 个待命名、2 段归属待核对
- **WHEN** 用户查看这场已结束的会议
- **THEN** 摘要同时写出这四个数字

### Requirement: Connection loss and same-name merge stay explainable

纪要服务连接中断时，界面 MUST 说明连接中断，以及文字稿和姓名已保存，并 MUST NOT 把底层英文异常当作唯一说明。把一组改成另一组已有姓名时，除永久合并外 MUST 提供保留两组并加上区分称呼的选择。首次生成、正文尚空时，纪要区 MUST 显示正在生成和可以取消，MUST NOT 继续提示选择模板后再点击生成。

#### Scenario: A dropped connection names the saved transcript

- **WHEN** 纪要请求在响应前连接中断
- **THEN** 失败说明包含「纪要服务连接中断」和「文字稿和姓名已保存」

#### Scenario: The same display name can stay on two groups

- **WHEN** 用户把一组改成另一组已有的姓名，并选择保留两组
- **THEN** 两组发言都不合并
- **AND** 新的显示名带有可区分称呼
