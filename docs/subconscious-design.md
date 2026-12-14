# 潜意识：单一出口与闭环账本

无人提问时，Agent 也可以主动发起对话。先想起一个具体的人，回顾共同经历，再结合联系偏好、时间和此前的回应做决定。没有新消息时，也可以问起对方之前提到的计划，或分享一个和共同兴趣有关的新想法。刚发过消息还没收到回应时给对方留出空间。日记、笔记和关系卡仍由记忆维护流程整理。

## 调度与零参数约束

配置 `agent.subconscious_interval_seconds`，默认 1800 秒，0 表示关闭。心跳每 60 秒检查一次，可通过 `runtime.heartbeat_interval_seconds` 调整；这只决定检查频率，模型仍按潜意识间隔调用。除此之外不引入任何概率、冷却或条数频控参数。

启动时从当前单调时钟安排首次评估；到期但前台忙就等后续心跳，不消耗本次机会。实际开始一次评估时安排下次时间，静默、模型错误、投递错误均不改变间隔。不补跑错过的轮次，同一进程不会并发执行多个潜意识循环。

旧配置 `subconscious_activity` 仅在配置入口换算固定间隔；旧 `.runtime/subconscious_state.json` 不读取也不删除。

## 材料与单一出口协议

每轮先提供背景，最后给出本轮决策指令。背景复用近期对话、前情摘要、日记、关系背景、笔记索引（静默期附带联想漂移）。有主动投递或暂缓记录时才附上 `<subconscious_ledger>`。反思不使用工具。有可达联系人时附上名单，标识为 `channel:user_id`，并附带每位联系人的最近来信时效（`last_inbound_ago`）与最近主动联系状态（`last_proactive`）。关系卡优先展示最近有过交流且当前可达的人。若近期对话里没有可达联系人，沿用已有联想轮换顺序为一位可达联系人留出位置，避免群聊挤满关系卡。展示顺序不指定收件人。生成和投递使用同一份联系人快照，发送前再检查可达性，不做姓名猜测或模糊匹配。

模型只通过单一动作出口返回 JSON：

```json
{
  "action": "speak",
  "recipient": "api:Alice",
  "text": "一条站得住的主动消息",
  "source_id": null,
  "hold_id": null
}
```

每条暂缓事项有一个跨重启稳定的 `hold_id`。补发时在 `speak` 中填入账本列出的对应编号，其他动作和普通主动消息均填 `null`。旧账本中的事项在读取时获得编号。

三种动作语义严格互斥：

- `speak`：交付对方正在等待的结果（提供整数 `source_id`，且未出现在 `notified` 中），兑现账本里等待原因已解除的 `hold`，或因时间推移、记忆浮现与真实关心自然开口（`source_id` 为 `null`）。`recipient` 必须在可达列表中；补发有指定收件人的事项还须匹配该收件人。补发结果时同时填写结果编号与事项编号。
- `hold`：仅当确实形成了面向具体对象的表达念头，但因明确免打扰时段、时间不合宜或对方暂时离线而主动按住时使用。`text` 用一句话记下本来想说什么及按住原因，只写入潜意识账本，不写入消息库或日记。`source_id` 固定为 `null`；模型误填的结果编号会被清空，后续补发结果时可在 `speak` 中使用该编号。已处于 `open` 状态的同一念头不重复追加。
- `quiet`：当前没有合适的内容，或只有重复的催问、空泛的寒暄，也没有新的待按住念头；`recipient`、`text`、`source_id` 均为 `null`，不编造沉默解释。当本轮无任何可达联系人时，Schema 将 `action` 收敛为 `["hold", "quiet"]`。

前台请求入口维护进程内版本号，包含新请求和已接受的 steering。评估开始时记录版本，生成完成后若前台忙或版本变化，本轮整体作废。每次投递重试前同样检查前台版本。

## 闭环账本（`.subconscious_ledger.json`）

工作区根目录下的 `.subconscious_ledger.json` 通过原子写与 `fsync` 持久化以下四类信息，并在每轮唤醒时确定性对账后按需选取与联系有关的记录：

1. **跨重启连续状态**：保存 `last_seen_cursor`、`last_reflection_at`、`drift_offset` 与 `consecutive_silent_cycles`（距上次成功主动开口已连续静默多少轮），同时结合最新外部互动时间展示真实静默跨度，消除「每轮只记得 30 分钟前」的单轮失忆。
2. **周期运行汇总**：保留最近 200 轮结果摘要，用于运行诊断。唤醒次数、开口次数和连续静默轮数不进入模型上下文。
3. **开口回响对账（`spoken`）**：保留最近 10 次主动开口记录。每次唤醒前利用 `MessageStorage.get_messages_in_cursor_range` 扫描后续真实用户消息（排除定时任务自动化输入）：若对方已回复，回填 `replied`、回复延迟与首条回复摘要；若未回复，显示已等待时长 `no_reply_yet`；若通道不可达或发送失败，记录 `not_delivered` 且当轮不推进 `last_seen_cursor`。
4. **按住事后复盘（`held`）**：保留最近 10 条按住记录。每次唤醒前对照后续消息进展更新 `aftermath`：对方先开口记为 `person_spoke_first`（附延迟与内容摘要），事项继续保持 `open`。成功补发时仅将匹配编号的事项标为 `followed_up`。若投递已持久化而账本尚未写入，重启后可通过消息里的事项编号和收件人恢复完成状态。缺少编号的历史消息不会关闭事项。

`proactive_receipts` 表仅在 `source_id` 非空时记录结果通知幂等回执；自由主动交流（`source_id` 为 `null`）不写入无引用的回执记录。

身份与记忆沿用同一条第一人称日记。私聊、群聊、观察和推测保留各自的来源；每次对外表达仍由 Agent 结合当时的受众和同意范围判断。

## 验证

运行自动化回归：

```sh
.venv/bin/python -m unittest tests.test_subconscious tests.test_agent_config tests.test_runtime_heartbeat -q
.venv/bin/python -m unittest discover -s tests -q
```

真实模型评审脚本使用合成经历、本地投递与账本落盘检查，不连接外部消息通道：

```sh
.venv/bin/python scripts/subconscious_review.py --config /path/to/config.yaml --output /tmp/subconscious-review.json
```
