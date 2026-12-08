# 停止时把排队消息退回输入框

- 状态：待验收
- 负责模块：Agent Inbox（`backend/agent/inbox.py`）、会话接口（`backend/api/sessions.py`）、Web 与 Flutter 聊天
- 基于：`v2@ed4baf98` · 关联：取代 `5f3000c5` 引入的「停止后暂停、下次发送时复活」

## 现状与问题

运行中继续发送的消息先进入 Inbox 排队（`state=accepted`），轮到时才由某一代运行认领。`5f3000c5` 让 Web 停止接口在取消排队输入时跳过人发的消息，改记为 `outcome="paused"`。这些消息在下一次人工发送时恢复排队（`accept_inbox_item_locked` 的 `resume_paused`），与新消息一起进入下一回合。

例子：运行中先后发送「改成蓝色」「再加个标题」，然后按停止，再发送「换个话题，帮我查天气」。新回合会同时处理三条消息，前两条是用户已经叫停的。界面只在输入框上方显示「已暂停，下次发送时一并处理」，用户需要逐条点「撤回」。

涉及的入口：

- 停止：`POST /api/agent/session/{id}/abort` 调用 `cancel_inbox_items(..., pause_human=True)`。v1 的停止接口一直直接取消，不受影响。
- 复活：`accept_inbox_item_locked(resume_paused=True)`。v1 发送用 `resume_paused=False` 避开它。
- 展示：历史接口返回 `paused_inputs`。Web 的 `ChatRoute` 和 Flutter 的 `chat_screen` 渲染暂停列表与撤回按钮。
- 同步发送 `POST …/message` 遇到暂停时返回 202 `outcome: "paused"`。

已核实：gw2 运行的 `19702f65` 不包含 `5f3000c5`。暂停状态只存在于运行过 v2 的开发库。

## 目标与范围

参照 Codex 和 Claude Code 的做法：停止会取消尚未认领的排队消息，并把内容放回输入框，由用户决定改写、重发还是删掉。之前排队的消息不会在之后自动运行。

完成后：

- 按停止后，排队消息的气泡消失。它们的文字、选中的技能和附件按发送顺序合并进输入框，排在用户正在输入的文字之前，以换行分隔。
- 下一次发送只包含输入框里的内容。
- 已被认领的输入仍归正在运行的那一代，不取消也不退回。停止的维护代际把它按 `aborted` 结算，未完成的回复和悬空的工具卡片一并收成中止（`settle_stopped_generation`，见 [v2 审查修复](v2-review-fixes.md)缺陷 1）；维护代际没能结算时，由孤儿扫描在领取过期后结算。模型下一回合会看到「[上一回合已被用户主动中断]」。

保留的行为：

- v1 停止接口、单条取消接口 `DELETE …/inbox/{item}` 不变。
- 平台输入（任务结果、恢复唤醒等）在停止时仍被取消，不退回。

本次不做：

- 编辑或单条撤回排队中的消息。
- 助理托管会话走任务控制的停止路径（`task_control`）。该路径不取消 Inbox，行为保持不变。

## 方案与取舍

**后端**

- `cancel_inbox_items` 删除 `pause_human`。Web 停止接口改为取消全部未认领输入，包括开发库里遗留的暂停行。
- 新增 `stop_unclaimed_inputs(session_id, user_id, typed_entrypoints=…)`，取代 `paused_human_inputs`。它在同一事务里取消全部未认领输入，并按发送顺序读出其中用户亲手输入的那些，返回 `id`、`client_message_id`、`text`、`selected_skills` 和附件资产 id。同一事务保证不会出现「已取消却没读到内容」。
  - 只退回 `typed_entrypoints` 里的入口：聊天发送的 `session_prompt` 和助理的 `HUMAN_ENTRYPOINTS`。由接口层传入，内核不认识产品入口名。Light「开始制作」等由服务端拼写正文的输入记为人工来源，但只取消、不退回。
  - 两端发送时会把选中技能写成 `@skill:名称` 前缀放进正文，同时单独提交 `selected_skills`。Web 还会在正文末尾追加 `[attachments]` 沙箱路径清单。退回时两者都去掉，避免重发后重复。
- 停止接口在原响应上增加 `returnedInputs`。附件使用资源中心列表的条目格式（`api/assets.py` 的 `asset_items`），两端可以复用「从资源中心添加附件」的现有路径。已删除或未就绪的资产会被略过。退回内容在中止运行之后才组装，资产查询不会拖慢停止；查询失败时只退回文字。
- 删除以下代码：
  - `accept_inbox_item_locked` 的 `resume_paused` 参数和复活分支，以及 v1 发送处对它的规避；
  - `wait_for_inbox_terminal` 的 `return_when_paused`；
  - 同步发送的 202 暂停分支；
  - 历史接口的 `paused_inputs`。

  同步发送被停止取消时恢复为原来的 409。

**过渡代码**

Inbox 认领与唤醒查询里的 `AgentInboxItem.outcome.is_(None)`，以及 `api/v1/activity.py` 的 `is_distinct_from("paused")` 暂时保留。它们让开发库遗留的暂停行既不被认领，也不被算作待处理工作，直到下一次停止把这些行取消。

删除条件：v2 合入 main 前，在运行过 v2 的数据库执行 `SELECT count(*) FROM agent_inbox_items WHERE state='accepted' AND outcome='paused'`。各库结果都为 0 后即可删除。

不写数据迁移的原因：v2 与 main 各有一条迁移链，由用户合并。为开发库的少量行新增迁移头，会增加合并冲突。

**客户端**

- Web：
  - `stopSession` 返回带 `returnedInputs` 的回执。
  - `useAbortSession` 在 `useMutation` 层的 `onSuccess` 里移除对应的乐观气泡，清掉这些消息的待确认发送标识（`confirmPendingSend`），并把 `mergeReturnedInputs` 的结果按会话存入 `useReturnedDrafts`。放在这一层而不是 `mutate()` 的回调，是因为页面在停止返回前卸载时后者不会执行。
  - 清掉发送标识的原因：发送时网络出错的消息会保留原标识，原样重发会被后端当成那条已取消的消息。
  - `ChatSessionView` 接管原先放在 `useAssistantExtras` 里的外部草稿状态。`useHandedBackDraft` 从存储取出退回内容，经 `Composer` 的 `draft.restored` 写回输入框，取出即删除，重新打开会话不会再写一次。
  - 删除暂停列表、撤回按钮、`cancelPendingInput` 和对应文案。
- Flutter：
  - `ChatApi.abort` 解析退回内容。
  - `ChatSessionController.stop` 移除乐观气泡，把退回内容追加到 `returned`；`returnedStops` 计数，相同文字第二次退回也会写入。
  - `ChatScreen` 在打开时和 `returned` 变化时取走退回内容（`takeReturned`），只写入输入框一次。离开页面时停止才返回的，下次打开时写入。
  - `ChatScreen` 交给 `Composer` 的草稿取路由草稿与退回内容中较新的一份，模板入口带来的提示词不会被旧的退回内容挡住。
  - `ComposerDraft.returned` 合并多条消息。`Composer` 按 `restored` 把文字排在前面，并加入技能和附件。
  - Light 话题页的输入条通过 `ChatInputState.returned` 只收回文字，因为它选的是本地照片而不是资源中心文件。输入条创建时已有退回内容的，也会写入。
  - 删除 `PausedInput`、`withdraw` 和对应文案。

**备选**

- 保留暂停，只在下一次发送时询问是否带上。这需要新增一张确认卡，而且离开页面后仍有不可见的排队状态。
- 停止时直接丢弃。这会让用户重新输入，附件也要重新选择。

两者都比退回输入框差。

## 验收

| 场景 | 起始条件与操作 | 可观察结果 | 定向测试或验证方法 |
|---|---|---|---|
| 退回排队消息 | 排队两条人工消息（含技能和 Web 附件清单）和一条平台输入，按停止 | 三条都变为 `canceled`；响应按顺序退回两条人工消息，去掉技能前缀和附件清单、附带资源条目；平台输入不退回 | [`test_stop_returns_queued_input.py`](../../backend/tests/unit/test_stop_returns_queued_input.py) 第一项 |
| 产品拼写的输入 | 排队一条 Light「开始制作」和一条聊天消息，按停止 | 两条都取消，只退回聊天消息 | 同文件 `test_stop_cancels_but_does_not_return_text_a_product_wrote` |
| 附件查询失败 | 退回时资产查询报错 | 停止成功，文字照常退回，附件为空 | 同文件 `test_a_failed_file_lookup_still_returns_the_words` |
| 停止后不复活 | 停止后发送新消息 | 新回合的模型请求只含新消息 | 同上 |
| 同步发送 | `POST …/message` 等待中被停止 | 返回 409，内容随停止响应退回 | 同文件 `test_a_synchronous_send_canceled_by_stop_is_refused` |
| 遗留暂停行 | 库中有 `outcome="paused"` 的接受行 | 不被认领、不算待处理工作；按停止后被取消并退回 | 同文件 `test_stop_cancels_and_returns_input_parked_by_an_earlier_v2_build` |
| 已认领输入 | 当前一代已认领一条输入，另有一条排队，按停止 | 只退回排队的一条，已认领的不被取消 | 同文件 `test_stop_leaves_claimed_input_with_the_run_it_belongs_to` |
| 流式中途停止 | 回复正在流式输出或工具正在执行时按停止；助理主会话随后再发一条 | 已认领的输入以 `aborted` 结算，回复收成 `aborted`，工具卡片关闭；同步发送返回这条回复；主会话的下一条被认领并回答 | [`test_stop_settles_stopped_generation.py`](../../backend/tests/unit/test_stop_settles_stopped_generation.py)、`test_assistant_queue.py::test_stop_mid_reply_leaves_no_claim_that_blocks_the_next_main_turn` |
| v1 发送 | 库中有遗留暂停行时通过 v1 发送 | 只绑定新消息的额度上限，遗留行不被唤醒 | `test_v1_routes.py::test_api_message_keeps_legacy_paused_input_and_binds_only_the_new_cap` |
| Web | 输入框已有文字时收到退回内容 | 退回文字排在前面，技能取并集，附件追加；乐观气泡移除 | `returned-input.test.ts`、`session-stop.test.tsx`、`Composer.skills.test.tsx` |
| Web 离开页面 | 停止返回前已离开页面 | 退回内容按会话保存，回到该会话时写入一次，再次打开不重复；相同内容重发会得到新标识 | `session-stop.test.tsx`、`ChatRoute.attachments.test.tsx` |
| Flutter | 同上 | 同上；Light 输入条只收回文字 | `chat_history_screen_test.dart`、`light_input_bar_test.dart` |
| Flutter 只写一次 | 关闭会话时停止返回；之后打开模板入口；再重新打开 | 打开时写入一次；模板提示词照常填入；重新打开不再写入 | `chat_history_screen_test.dart`「what a Stop put back goes into the input once」 |

## 交付与文档去向

- 兼容：旧版客户端忽略 `returnedInputs`。停止后排队消息直接消失，与 `5f3000c5` 之前一致。新版客户端遇到没有 `returnedInputs` 的旧后端时，只是不回填。
- 回退：还原本次提交即可。没有持久化格式变化。
- 本地验证（2026-12-07，基于 `v2@ed4baf98`）：
  - 后端：新增 4 项；与 Inbox、停止、v1、历史和助理停止相关的 21 个文件共 272 项通过。`make check-kernel` 190 项通过。
  - Web：TypeScript 检查通过。定向 8 个文件 46 项通过。`src/features/chat` 全量另有 2 个文件 9 项失败，它们不导入本次改动的模块。
  - Flutter：定向 18 个文件 134 项中 133 项通过。未通过的 `execution_conversation_test` 是长按复制只取到一个词，不经过停止路径。仓库内 `pubspec.lock` 与本机 Flutter 3.44.4 无法按锁定版本解析，测试使用临时解析，未提交锁文件改动。
- 合入后复查（2026-12-07，基于 `v2@bc693d30`）：独立复查发现 7 处问题，均已按上文方案修复：
  - Web 附件清单被当作正文退回；
  - Flutter 每次打开会话重复写入；
  - Flutter 退回内容挡住模板提示词；
  - Light「开始制作」的正文被退回；
  - 原样重发沿用已取消的发送标识；
  - 停止返回前离开页面或附件查询失败时丢失内容；
  - 架构说明仍描述暂停行为。
- 复查修复的本地验证：
  - 后端：新增 2 项。停止、Inbox、v1、助理停止、Light 制作与技能相关的 12 个文件共 265 项通过。`make check-kernel` 190 项通过。
  - Web：TypeScript 检查通过，定向 11 个文件 77 项通过，改动文件的 ESLint 只剩 v2 原有问题。
  - Flutter：`test/features/chat` 与 `test/features/light` 共 447 项通过、4 项失败。失败的 `execution_conversation_test`、`assistant_cards_test`（2 项）、`empty_state_greeting_test` 在 `v2@ed4baf98` 上同样失败。新增用例在修复前的代码上失败。
- 交付记录：2026-12-07 经 PR #303 合入 v2；复查修复 2026-12-08 经 PR #306 合入 v2。均未部署。
- 待验收：发布到测试环境后，Web 和 App 各做一次「运行中连发两条（含技能和附件）、按停止、确认内容回到输入框、再发送只处理新内容」。
