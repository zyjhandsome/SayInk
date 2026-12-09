# 说话人区分走查汇总与修改方案（2026-12-08）

这份文档汇总了从用户视角对「说话人区分」（用户口中的“多人人物识别”）的完整走查。内容包括实测结果、问题清单、已经确认或仍待验证的根因，以及按优先级排列的修改方案。新的编码代理可以只读这份文档和同目录下的素材开始工作，不需要依赖原对话或临时目录。

## 修复后复测（基于 3.0.17 的工作区）

| 场景 | 实测结果 |
|---|---|
| 会议播放同一段 31.71 秒双人视频 | Windows 真实回环「电脑声音」和「混合音源」各测三场。六份导出中，视频的四段发言都按 1、2、1、2 归属。混合音源的一场额外采到一段麦克风声音，独立标为待确认。 |
| 混合音源加入本地第三人 | 用独立的受控音轨模拟本地发言。视频四段均标为系统声音，顺序为 1、2、1、2；本地发言标为麦克风和说话人 3。 |
| 文件中的重叠发言 | 原重叠素材 00:16 现在提示回听，Markdown 保留“归属待核对”。清晰对照录音的四段没有误报。重叠段仍需用户回听确认。 |
| 会中撤销更正 | 原编号 2 被错改成 1 后撤销，数据库和声纹确认状态均恢复，下一次相同声音仍分到 2。 |
| 文件导入异常退出 | 首段预览后强制退出，检查点保存到 8.1 秒。重启后继续，第一条新预览包含第二段，最后两份文件按原顺序和标题归档。恢复时模型未就绪仍可重试。恢复会重新读取已完成部分来重建声纹，已保存文字跳过语音转写。 |
| 自动姓名、历史标签和导入重试 | 含多个分句的邮件转述不再命名。自动姓名可查看原句、确认或驳回。快捷键单次转写没有“已区分说话人”标记。按钮多选确认及普通识别失败的选项预填保留。 |

以下为 3.0.15 的原始问题、证据和验收方案。

- 版本：SayInk 3.0.15（`07f7603`，`main`）
- 环境：Windows，Python 3.10（`py -3.10`，PyQt6 6.11.0），真实本地 Fun-ASR-Nano 与 CAM++ 模型，隔离的配置目录和数据库
- 素材目录：[speaker-walkthrough-20261208/](speaker-walkthrough-20261208/)

## 结论

清晰的轮流发言走文件导入时，可以完成识别、核对、改名、复制和导出的全过程。会议模式下播放电脑视频时，无论音源选「电脑声音」还是「混合音源」，**两个人都会在会议进行中被合并成一个人**，导出稿署错名。根因已经用不依赖硬件的脚本稳定复现，需要最先修复（P0-1）。

其余问题集中在纠错和恢复：重叠发言以确定的姓名展示；误更正归属后无法撤销，也无法改回「待确认」；文件导入中途崩溃会丢失已经显示的预览和排队文件；转述别人的自我介绍会给整组发言挂错名；点按钮导入会跳过确认卡。

## 走查路径与实测结果

| 用户步骤 | 结果 |
|---|---|
| 找到入口 | 现场会议从「会议 → 开始会议」进入，已有录音从「会议 → 导入音视频」进入。会议模式总会启用说话人区分；持续转写只在「电脑声音」或「混合音源」下启用（[recognition_settings.py](../sayink/recognition_settings.py#L114-L119)）。开始前界面没有说明这一区别。 |
| 导入并等待 | 导入约 32 秒的中英双人录音，界面依次显示读取、识别进度和逐段预览，完成后自动打开「文字稿」。取消选择文件不会创建会议；全静音文件提示「没有识别到文字」，也不会留下空记录。 |
| 核对人物 | A、B、A、B 四段在 00:00、00:09、00:16、00:25 正确分段，并根据自我介绍显示「张三、Alice、张三、Alice」（[截图](speaker-walkthrough-20261208/file-import/transcript.png)）。 |
| 改名并交付 | 把「张三」改为「主持人」后两段同步更新；复制的文本和导出的 Markdown 一致；关闭并重开数据库后改名仍在（[导出](speaker-walkthrough-20261208/file-import/transcript.md) · [复制](speaker-walkthrough-20261208/file-import/copied.txt)）。 |
| 现场会议中断 | 模拟采集设备中断后显示「采集已暂停」，点「继续采集」回到同一场会议。强制结束进程后重开，会议标为「已中断」，已写入的三段发言、归属、人工姓名和标记都保留。 |
| 文件导入中断 | 首段预览已出现、另有一个文件排队时强制结束进程，重启后会议、待保存结果和队列均为零。主动点「停止识别」则会保留已完成的段落。 |
| 会议模式播放视频 | 同一段 31.7 秒双人视频，「电脑声音」和「混合音源」各测两场。四场都录到四段对白，会后全部合成一人。直接导入同一个 MP4 则正确分成两人（详见 P0-1）。 |
| 混合音源加本地第三人 | 用受控音轨注入模拟：视频双方分为 1、2，本地麦克风的王明为 3，来源标注正确（[results.json](speaker-walkthrough-20261208/injection/results.json)）。这一项来自音轨注入，不是真实设备采集。 |

## 问题清单

| 编号 | 优先级 | 问题 | 根因状态 |
|---|---|---|---|
| P0-1 | 最高 | 会议模式（电脑声音、混合音源）会中把已区分的两人合并，导出单人稿 | 已确认，有离线复现脚本 |
| P1-2 | 高 | 重叠发言以确定的姓名展示，没有待核对提示 | 已复现；定位到证据未落库 |
| P1-3 | 高 | 误更正归属后无法撤销或改回「待确认」，候选名单会丢人，原样保存也会锁定 | 已确认（代码） |
| P1-4 | 高 | 文件导入崩溃后丢失已显示的预览和等候队列 | 已复现；定位到结果只在内存 |
| P1-5 | 高 | 转述的自我介绍被当作本人；自报后接问句又漏命名 | 已确认（规则） |
| P2-6 | 中 | 点按钮导入跳过确认卡、只能选单个文件；失败重试丢失选项 | 已确认（PyQt6 6.11 下判断失效） |
| P3-7 | 低 | 持续转写何时启用说话人区分不易发现；粘贴到光标处的是纯文本 | 体验建议 |

### P0-1 会中增量重聚类把两个人合并成一个

**现象。** 会议模式下播放 [two-speaker-interview.mp4](speaker-walkthrough-20261208/media/two-speaker-interview.mp4)，「电脑声音」只打开扬声器回环，「混合音源」同时打开本机麦克风和回环（麦克风电平约 0.0001，未另行讲话）。两种音源都在会中先正确显示「1、2、1」，第三段写入后第二段被改归「1」，第四段也落到「1」，最终导出单人稿。混合音源因为第一段有「我叫张三」，导出稿变成「张三：my name is alice…」。

| 场景 | 归属变化（seq: speaker） | 证据 |
|---|---|---|
| 电脑声音 | `0:1` → `0:1,1:2` → `0:1,1:2,2:1` → `0:1,1:1,2:1` → 结束 `1,1,1,1` | [run-2/system.json](speaker-walkthrough-20261208/live-playback/run-2/system.json) · [run-1/system.md](speaker-walkthrough-20261208/live-playback/run-1/system.md) |
| 混合音源 | 同上，`route` 均为 `system`，名称 `{1: 张三}` | [run-2/mixed.json](speaker-walkthrough-20261208/live-playback/run-2/mixed.json) · [run-1/mixed.png](speaker-walkthrough-20261208/live-playback/run-1/mixed.png) |
| 直接导入同一个 MP4 | `1,2,1,2` | [file-control/transcript.png](speaker-walkthrough-20261208/live-playback/file-control/transcript.png) |

**用户影响。** 用户即使在 Alice 刚说完时核对过归属是对的，会后拿到的记录仍然署错名，纪要里的待办负责人随之错误。线上会议（腾讯会议、Zoom、播放录屏）正是「电脑声音」「混合音源」的主要场景。

**根因（已确认）。** 运行 [live_recluster_repro.py](speaker-walkthrough-20261208/scripts/live_recluster_repro.py)，可以不依赖声卡复现同样的结果：

```text
clip 0 gold=A online=1 profiles=1
clip 1 gold=B online=2 profiles=2
clip 2 gold=A online=1 profiles=2
  live recluster -> {0: 1, 1: 1, 2: 1} profiles=1
clip 3 gold=B online=1 profiles=1
final {0: 1, 1: 1, 2: 1, 3: 1} profiles 1
cosine(A centroid, B centroid) = 0.3057
```

同一段素材如果不执行会中重聚类，结束时的 `bounded_final_assignments` 会给出正确的 `{0: 1, 1: 2, 2: 1, 3: 2}`。问题链如下：

1. 第三段写入后，[reconcile_live_speakers](../sayink/meeting_session.py#L1260-L1328) 达到 `LIVE_RECLUSTER_MIN_TURNS = 3`，对已有的三段调用 `reassign_turns`。
2. 此时 A 有 2 段约 15.8 秒，B 只有 1 段约 6.3 秒。没有任何一组同时满足 `MIN_CLUSTER_TURNS = 3` 和 `MIN_CLUSTER_SECONDS = 8.0`，[_fold_small_clusters](../sayink/speaker_clustering.py#L302-L412) 进入兜底分支，只把 A 当作参考声音。B 不满足保留条件（段数或时长不够），而它与 A 的 CAM++ 余弦为 0.3057，刚好超过 `DISTINCT_VOICE_SIMILARITY = 0.30`，于是被并入 A。
3. [_sync_speakers_reassignments](../sayink/meeting_session.py#L1144-L1156) 调用 [apply_reassignments](../sayink/meeting_speakers.py#L530)，按新的归属重建声纹档案。说话人 2 的档案消失，`speaker_count` 降为 1，A 的质心也混入了 B 的声音。
4. 第四段 B 只能匹配到唯一的档案 1。结束时 [final_assignments](../sayink/speaker_clustering.py#L595-L628) 根据 `speaker_count` 判断“只有一个声音”，把 `max_speakers` 定为 1，[_enforce_speaker_cap](../sayink/speaker_clustering.py#L415-L450) 将所有段落强制并为一人。
5. 文件导入在全部段落识别完后才做一次最终聚类，两组都已超过 8 秒，不会触发第 2 步，所以结果正确。

两种音源结果相同，说明问题不在采集环节。另外，此前用音轨注入做的「电脑声音」测试得到正确的 1、2、1、2，与真实播放的结果不同。推测是注入的节奏或分段方式让第 3 步没有发生，新代理需要用注入脚本的日志核实，不要把它当作“已经正常”的证据。

**修改方案。** 按以下顺序修改，每一步都单独可测：

1. **会中重聚类不合并在线已经区分开的说话人，除非证据很强。** 在 `reconcile_live_speakers` 调用聚类时传入“会中模式”（例如 `reassign_turns(..., live=True)` 或一个 `merge_floor` 参数）。会中模式下，两个已经拥有不同在线编号、且都有可学习样本的组，只有在质心相似度达到 `cluster_threshold`（CAM++ 当前为 0.6）时才允许合并。低于这一阈值时，小组保留自己的编号，合并留给会后的最终聚类判断。允许会中继续做的事：给待确认段落找归属、拆分、纠正明显的碎片。
2. **最终聚类的人数上限不能被会中合并“锁死”。** `final_assignments` 里判断 `multi_voice_candidates` 时，除了当前 `speaker_count`，还要参考本场会议出现过的最大在线人数（在 `MeetingSpeakerSession` 中记录 `peak_speaker_count`，或者保留每段的原始在线编号）。只要曾经出现过两个及以上可学习的声音，就不能把上限定为 1。
3. **重建档案时保留被合并组的原始证据。** `apply_reassignments` 合并组时，保留被合并组的观测或原始编号，使后续段落和最终聚类仍能把它重新分出来，而不是只剩一个混合质心。
4. **会中改动归属时给出可见提示。** 会中重聚类改变了已经显示过的归属时，在对应段落显示一次「归属已调整」，避免用户以为之前核对过的结果仍然有效。

不要只靠把 `DISTINCT_VOICE_SIMILARITY` 调低来修。0.3057 与 0.30 只差 0.006，换一段素材就会再次越线；调低还会让同一个人被拆成多人。任何阈值调整都必须同时跑下面的拆人基准。

**验收标准。**

- [live_recluster_repro.py](speaker-walkthrough-20261208/scripts/live_recluster_repro.py) 输出 `RESULT PASS`，最终为 `{0: 1, 1: 2, 2: 1, 3: 2}`，且每一步会中重聚类后 `profiles` 保持 2。
- 新增单元测试（建议放在 `tests/test_meeting_live_speakers.py` 或 `tests/test_speaker_clustering.py`）：用合成向量构造“A 两段约 16 秒、B 一段约 6 秒、余弦约 0.31”，会中模式下 B 不被并入 A；再构造“同一人被拆成两段碎片、余弦 ≥ 0.6”，会中仍会合并。
- 会中重聚类合并后再结束会议，最终人数上限不为 1。
- 真实设备复测：用 [live_playback.py](speaker-walkthrough-20261208/scripts/live_playback.py) 分别以 `system` 和 `mixed` 播放视频，会中、会后归档和导出三个时点都为「1、2、1、2」。
- 现有说话人测试和基准不回退（见“回归验证”）。

### P1-2 重叠发言以确定的姓名展示

**现象。** [overlap.wav](speaker-walkthrough-20261208/media/overlap.wav) 中两人同时说话约 5.6 秒。00:16 这一段只留下 Alice 的英文，却署名张三，也没有待核对提示（[overlap.png](speaker-walkthrough-20261208/overlap/overlap.png)）。

**用户影响。** 任务或承诺可能被记到错误的人名下，而用户没有任何理由去怀疑这一段。

**定位。** [SpeakerActivityGuard](../sayink/speaker_activity.py#L43) 已经能给出 `ActivityEvidence.overlaps` / `unresolved`（`unsafe` 为真时样本不参与学习），但这一判断只影响声纹学习，没有随段落保存，也没有显示在界面上。段落仍会按最近的声音分配一个确定的编号。

**修改方案。**

1. 在会议段落记录中增加“归属待核对”标记（例如 `speaker_uncertain` 及原因：重叠、多声音、样本不可学习），写入 `history` 表，提供旧库迁移。
2. 来源：`ActivityEvidence.unsafe`、样本 `learnable=False` 且被分配到非 0 编号、以及 P0-1 中会中归属被调整过的段落。
3. 文字稿对这些段落显示「请回听核对」，点击后跳到对应播放位置。用户确认或更正归属后清除标记。
4. 复制、导出时保留一个轻量提示（例如 `（归属待核对）`），保证与界面一致。纪要生成时不要把待核对段落的发言人当作确定的负责人。
5. 后续可选：允许按文字位置或播放位置把一段拆成两段，再分别指定发言人。

**验收标准。** 用 [edge_cases.py](speaker-walkthrough-20261208/scripts/edge_cases.py) 导入重叠素材，00:16 段显示「请回听核对」，导出稿带提示；清晰轮流发言的素材不出现该提示。数据库关闭重开后标记仍在。

### P1-3 误更正归属后无法恢复

**现象。**

- 把「待确认」段落误归给某人后，候选项里没有「待确认」，无法改回。
- 把 Alice 唯一的一段误归给 Bob 后，Alice 从候选名单中消失。
- 打开一段后不做修改直接点「应用更正」，归属仍会被锁定，已有纪要被标为文字稿已变更、需要核对。

**定位。**

- 候选名单只取当前段落中出现的编号：[meeting_page.py](../sayink/ui/meeting_page.py#L3559-L3562)，没有合并本场已命名的说话人。
- [correct_segment_speaker](../sayink/meeting_session.py#L2534-L2564) 拒绝 `speaker_id <= 0`，所以无法设回待确认。
- [set_segment_speaker](../sayink/meeting_store.py#L1533-L1555) 的条件是 `speaker_id != ? OR speaker_locked = 0`：编号没变但尚未锁定时也会执行更新，设为锁定并写入 `transcript_changed = 1`。

**修改方案。**

1. 候选名单 = 当前段落中的编号 ∪ `get_speakers()` 中本场已命名的说话人，名称照常显示。
2. 增加「恢复待确认」选项：把该段设为 `speaker_id = 0`、`speaker_locked = 0`，由后续重聚类重新判断。需要同步 `MeetingSpeakerSession` 的确认状态。
3. 增加「撤销本次更正」：记住更正前的 `(speaker_id, speaker_locked)`，在状态提示中提供撤销入口（同一场会议最近一次即可）。
4. 原样保存不写库：对话框中所选编号与当前编号相同时直接关闭，不锁定、不标记纪要。需要“确认这段归属无误”时，提供单独的「确认归属」按钮，它只锁定，不改变编号。
5. 与 [speaker-auto-naming.md](speaker-auto-naming.md) 的规则保持一致：更正或恢复后重新执行自动命名检查。

**验收标准。** 上述三种误操作都能在两步之内恢复到原状态；原样点确定不改变 `speaker_locked` 和纪要状态；关闭重开数据库后结果一致。会中（`STATUS_LIVE`）和会后（`ENDED` / `INTERRUPTED`）都要覆盖。

### P1-4 文件导入崩溃后丢失预览和队列

**现象。** 首段预览已出现、另有一个文件排队时强制结束进程。重启后会议、待保存结果和等候队列都为零。

**用户影响。** 长录音（一两个小时）识别到一半时崩溃或断电，用户以为已经看到的文字被保存了，实际需要从头再来；排队的其他文件也要重新选择。

**定位。** 识别循环把结果保存在内存中的 `rows`（[media_import.py](../sayink/media_import.py#L395)），只有全部完成或主动取消时才一次性提交。等候队列 `self._media_queue` 也只在内存中（[meeting_session.py](../sayink/meeting_session.py#L792)）。现有的 `meeting_pending_state.json` 只覆盖会议段落和结束状态的重试，不包括文件导入。

**修改方案。**

1. 文件导入开始时就创建状态为“导入中”的会议记录（或单独的检查点文件），每完成一段就写入文字、时间位置、原始在线编号和来源文件，以及已处理到的音频位置。
2. 等候队列和每个文件的导入选项（标题、语言、模型、会议时间）一并持久化，可以复用 pending sidecar 的原子写入。
3. 启动时如果发现未完成的导入，显示「上次导入未完成」：提供「从中断处继续识别」和「仅保留已完成部分」，以及恢复等候队列。
4. 继续识别时从记录的位置开始。说话人编号需要在最终聚类时整体重算，因此检查点里要保存声纹向量，或者在继续时重新提取已完成部分的向量。
5. 进度区显示“已保存到 mm:ss”，让用户知道哪些内容已经安全。

**验收标准。** 在首段预览出现后强制结束进程，重启后能看到已完成段落和排队文件，选择继续后最终结果与不中断时一致（文字一致，说话人分组一致）。

### P1-5 姓名推断把转述当作本人

**现象。**

- 「她的邮件写着：大家好，我是张三。」使该组被命名为张三，后续「我会在周五提交」也以张三的名义导出。
- 真实的「大家好，我是张三。大家能听到吗？」因为句中有问号而整段跳过，漏掉姓名。

**定位。** [infer_speaker_names](../sayink/speaker_naming.py#L112-L156) 按整段判断：`_REPORTED`（第 40 行）只识别「说/讲过/表示/提到 + 标点」等少数转述词，不包括「写着」「邮件里」「他介绍说」等；`_UNSAFE`（第 39 行）只要整段出现任意问号或引号就放弃整段。

**修改方案。**

1. 先按 `_CLAUSES` 分句，再逐句判断：只有包含自我介绍的那个分句及其直接前文没有转述、引用、假设标记时才采纳。同一段里其他分句带问号不影响。
2. 扩充转述标记：「写着」「写道」「邮件/消息/信里」「据…说」「他/她介绍(说)」「转告」及英文 `wrote`、`according to`、`her email` 等。转述标记出现在自我介绍分句之前时，该分句不采纳。
3. 证据含糊时保留编号。文字稿中自动命名的姓名旁增加“依据”入口，显示触发命名的原句，并提供「确认」「驳回」；驳回后该组恢复编号，不再自动命名。
4. 同步更新 [speaker-auto-naming.md](speaker-auto-naming.md) 的规则说明。

**验收标准。** 在 `tests/test_speaker_naming.py` 中增加上面两个例子以及「我是张三，对吧？」「他说：我是李四」等变体；原有正例和误提及用例全部通过。

### P2-6 按钮导入跳过确认卡，失败重试丢选项

**现象。** 点「导入音视频」只能选单个文件，选完立即开始识别，没有标题、语言、模型和会议时间的确认卡；拖入同一文件则会显示确认卡。后台失败后点「重新导入」，标题回退为文件名，语言、模型和时间选项也丢失。

**根因（已确认）。** [import_media](../sayink/ui/meeting_import_controller.py#L478-L497) 用 `file_dialog.getOpenFileName is not _ORIG_GET_OPEN_FILE_NAME` 判断测试是否替换了文件对话框。在 PyQt6 6.11.0 中，每次访问 `QFileDialog.getOpenFileName` 都会得到新的绑定对象：

```text
>>> a = QFileDialog.getOpenFileName
>>> a is QFileDialog.getOpenFileName, a == QFileDialog.getOpenFileName
(False, True)
```

所以生产环境总是进入为测试准备的单文件、直接开始的分支。[retry_failed_media](../sayink/ui/meeting_import_controller.py#L1007-L1024) 只保存了失败文件路径，没有保存当次的导入选项。

**修改方案。**

1. 去掉基于身份比较的分支。生产代码始终走 `getOpenFileNames` → `confirm_and_begin_media_paths`，测试改为通过依赖注入或显式 patch `getOpenFileNames` 来替换对话框。
2. 确认卡上说明本次是否启用说话人区分。
3. 失败时把该文件的导入选项与路径一起保存（与 P1-4 的持久化共用结构）。「重新导入」打开预填了上次选项的确认卡，用户可以修改后再开始。

**验收标准。** 在 PyQt6 6.11 下点按钮可以多选文件，并且显示确认卡；失败重试时确认卡带有上次的标题、语言、模型和时间。增加一个不 patch `getOpenFileName` 的测试，断言会调用确认卡。

### P3-7 发现性

- 持续转写只在「电脑声音」「混合音源」下区分说话人，编号只出现在历史记录里，粘贴到光标处的是纯文本。建议在音源选择处加一句说明，并在历史条目上标出“已区分说话人”。
- 会议设置里写明姓名来自自报或手动命名，不做身份验证（与 [meeting-speaker-eval.md](meeting-speaker-eval.md) 的对外口径一致）。

## 建议的实施顺序

| 阶段 | 内容 | 说明 |
|---|---|---|
| 1 | P0-1 第 1、2 步，加单元测试和离线复现脚本 | 先让 `live_recluster_repro.py` 通过，再做真实设备复测 |
| 2 | P0-1 第 3、4 步；P2-6 | P2-6 改动小、风险低，可以并行 |
| 3 | P1-3 | 只涉及纠错路径，不影响自动识别 |
| 4 | P1-2 | 需要数据库迁移，与 P1-3 共用“段落状态”展示 |
| 5 | P1-5 | 规则和测试改动，独立 |
| 6 | P1-4 | 改动面最大（持久化 + 启动恢复 + 继续识别），单独提交 |
| 7 | P3-7 | 文案 |

每个阶段单独提交，提交前运行下一节的回归验证。

## 回归验证

在仓库根目录运行（`py -3.10` 是装有 PyQt6 6.11.0 的解释器）：

```powershell
# 离线复现 P0-1（修复前 FAIL，修复后应 PASS）
py -3.10 docs/speaker-walkthrough-20261208/scripts/live_recluster_repro.py

# 说话人相关单元测试
py -3.10 -m pytest -q tests/test_speaker_clustering.py tests/test_meeting_live_speakers.py `
  tests/test_meeting_speakers.py tests/test_meeting_speaker_accuracy.py tests/test_speaker_naming.py `
  tests/test_speaker_turns.py tests/test_speaker_activity.py tests/test_separate_capture_lanes.py `
  tests/test_meeting_session.py tests/test_meeting_store.py tests/test_media_import.py `
  tests/test_meeting_reliability.py tests/test_meeting_ux.py tests/test_meeting_ui_fixes.py

# 2026-12-08 修改前基线：上面 14 个模块共 559 项全部通过（PowerShell 中先设 $env:QT_QPA_PLATFORM='offscreen'）

# 拆人 / 并人基准（不能回退）
py -3.10 tools/meeting_speaker_bench.py docs/speaker-walkthrough-20261208/media/manifest.json --backend campplus
```

修改聚类阈值或合并条件时，还要用 [meeting-speaker-eval.md](meeting-speaker-eval.md) 中已有的 AISHELL-4 和公开视频评测重新跑一遍，同时报告拆人率、并人率和待确认率。

真实设备复测需要可用的扬声器和回环设备。脚本会在自己所在目录写入 `run-*` 等输出（已在 [scripts/.gitignore](speaker-walkthrough-20261208/scripts/.gitignore) 中忽略）：

```powershell
py -3.10 docs/speaker-walkthrough-20261208/scripts/live_playback.py `
  docs/speaker-walkthrough-20261208/media/two-speaker-interview.mp4 system mixed
```

## 素材说明

| 路径 | 内容 |
|---|---|
| [media/](speaker-walkthrough-20261208/media/) | `two-speaker-interview.mp4`（31.7 秒，张三中文 / Alice 英文轮流）；`two-speakers.wav` 及拆分的 `turn0-3.wav`、`manifest.json`（基准清单）；`overlap.wav`（含约 5.6 秒重叠）；`silence.wav`；`third-speaker-microphone.wav`、`injected-local-mic.wav`（本地第三人） |
| [file-import/](speaker-walkthrough-20261208/file-import/) | 文件导入全流程的截图、导出、复制结果和数据库 |
| [overlap/](speaker-walkthrough-20261208/overlap/) | 重叠发言截图和数据库 |
| [live-playback/](speaker-walkthrough-20261208/live-playback/) | 两轮真实设备播放的归属时间线（`*.json`）、导出稿、截图、设备日志；`file-control/` 为同一 MP4 直接导入的对照 |
| [injection/](speaker-walkthrough-20261208/injection/) | 音轨注入的三人测试结果 |
| [scripts/](speaker-walkthrough-20261208/scripts/) | `live_recluster_repro.py`（P0-1 离线复现）；走查时使用的 UI 驱动脚本（`file_import_walk.py`、`edge_cases.py`、`live_playback*.py`、`injected_sources_probe.py`、`file_control_walk.py`），素材路径已指向 `media/` |

所有音频都是合成或受控录制的素材，不含真实会议内容。

## 注意事项

- 这些结果说明对应的成功和失败场景可以复现，不代表真人远场会议的总体准确率。总体准确率仍需按 [meeting-speaker-eval.md](meeting-speaker-eval.md) 用带标注的现场录音衡量。
- P1-2、P1-4 的定位来自代码阅读，修改前请先用对应脚本复现并确认数据流。P0-1 的根因和 P2-6 的判断失效已经通过脚本验证。
- 不要改动用户真实配置目录或数据库；UI 脚本都使用独立的配置目录和数据库。
- 修改自动命名、更正归属或纪要同步的行为时，同步更新 [speaker-auto-naming.md](speaker-auto-naming.md)。
