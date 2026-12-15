# Proposal

## Why

会后文字稿、确认框和已经生成的纪要会对同一次发言人更正给出不同结论。复制或导出后，接收文件的人看不到应用内的「需核对」提醒，可能按错误负责人执行。

## What Changes

- 代读他人介绍和「举个例子」不再当作本人自报；英文自报不再要求首字母大写。
- 改正自报姓名后，建议姓名、复制文字稿和确认框使用同一结果；已锁定的姓名只提示冲突。人名用字纠正不进入全局词汇。
- 待办若只依据归属待核对或归属已调整的段落，负责人显示为待确认。
- 纪要已过期时，复制和导出纪要要先选择核对、重新生成，或外发并标明待核对。只导出文字稿不拦截。全部恢复到生成时的正文和归属后，取消过期提示。
- 会后和生成前显示发言人核对摘要。同名冲突、整组姓名变化、姓名保存失败和纪要连接中断使用明确中文说明。真同名时可以保留两组并加上区分称呼。
- 首次生成时，空白纪要区只显示进度、取消和已保存状态。

## Capabilities

### New Capabilities

- `meeting-speaker-review`: 会后发言人核对、姓名依据、纪要负责人确定性，以及过期纪要的复制与导出。

### Modified Capabilities

## Impact

- `sayink/speaker_naming.py`：自报过滤与英文姓名。
- `sayink/minutes_render.py`：待确认负责人。
- `sayink/meeting_session.py`、`sayink/meeting_store.py`：改正文后重算姓名、过期标记与生成时快照。
- `sayink/minutes_generator.py`：连接中断的中文说明。
- `sayink/ui/meeting_page.py`、`sayink/ui/meeting_live_controller.py`、`sayink/ui/meeting_workspace_chrome.py`：核对摘要、确认框、复制导出选择、合并时保留两组。
- `sayink/asr_correction.py` 的调用处：自报名纠正不学习为全局词汇。
