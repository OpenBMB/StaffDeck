# 对话端 v2 · 消息区（`v2/messages/`）

`ChatV2MessageList` 是 v2 消息区的唯一入口：接收 `chat: UseChatSession`，渲染
`chat.displayedMessages`，包含用户气泡、助手工作卡、执行过程、引用、产物、
错误/重试、转人工、A2UI 表单与定时任务草案。

## 接入方式（给 integration 任务）

消息区自带滚动容器（`.cv2-messages`），并复用 `chat.chatMessagesRef` 与
`chat.handleChatMessagesScroll` 做「贴底自动滚动」。因此它应**直接替换**
外壳里的 `.chat-v2__thread` 占位：

```tsx
// v2/ChatPageV2.tsx
<header className="chat-v2__head">…</header>

<ChatV2MessageList chat={chat} />

<div className="chat-v2__composer-dock">…</div>
```

```tsx
import ChatV2MessageList from './messages/ChatV2MessageList';

// 可选：换掉默认空态；默认是一句「员工会自动继续，不会等确认」的说明。
<ChatV2MessageList
  chat={chat}
  emptyState={<ChatV2Empty />}
/>
```

- 数据源只有 `chat`：消息区**不取数、不建会话、不发消息**；发送/停止仍由现有
  Composer + `useChatSession` 负责。
- 点击产物下载会走现有 `HarnessArtifactDownloads`（鉴权 blob、打包进度都在里面）；
  用户附件也会在点击时走既有鉴权下载。两者都是用户点击触发的网络动作。
- `renderFallback?(view)` 可替换「整条消息回退」的默认实现（默认是现有
  `MessageBubble`，仅 `tool` 等非 user/assistant 角色会走到）。

## 块类型覆盖与回退

| 消息 / 块 | v2 渲染 | 说明 |
|---|---|---|
| 用户消息 | `.cv2-user` 蓝底气泡 | 右对齐，署名行「你 · 时间」；`/skill`、`/sop` 命令显示为 chip，气泡里只留要求文本 |
| 用户附件 | 图片页面内预览 / 文件鉴权下载 | 无会话上下文（draft）时降级为纯展示，不伪造可点按钮 |
| 助手正文 | `.cv2-card` 白色工作卡 | 头像 + 姓名 + 岗位 + 时间；正文走现有 `MarkdownMessage` |
| 执行过程 | `ChatV2RunCard` | 步骤节点、状态、单步耗时、工具行（工具名用等宽字），可折叠 |
| 富轨迹（MCP App / 代码 / 输出） | 回退现有 `ExecutionRecord` | 整轮回退，避免 v2 与旧样式在一张卡里混排；判定见 `traceNeedsLegacyRecord()` |
| 引用 | `ChatV2Citations` | 编号 chip（`[n]` 上标语义）+ 来源标题；网页来源直接开原文，知识引用走 `chat.setActiveCitation` |
| 产物 | 现有 `HarnessArtifactDownloads` | 复用下载/打包/图片预览能力，v2 只加容器间距 |
| 错误 / 重试 | `ChatV2ErrorCard` | 重试 = 用 `chat.sendQuickText` **重发上一条用户提问**，走正常发送链路；表单提交那条提问不提供重试（重发会丢结构化槽位） |
| 转人工 | `ChatV2HandoffCard` | 只读状态卡：目标人、已收集信息、「去待回答处理」（`chat.openHandoffInbox`）与场景候选追问 |
| 建议动作 | `.cv2-actions` 按钮 | `type: 'handoff'` 用暖色；点击 `chat.sendQuickText` |
| A2UI 表单 | 现有 `SlotFormCard` | 提交走 `chat.submitSlotForm(form, values, sceneIdOf(item))`；只有最新一条助手消息挂表单（历史表单不可提交） |
| 定时任务草案 | 现有 `ScheduledDraftCard` | 确认/忽略走 `chat.confirmScheduledTask` / `chat.dismissScheduledTaskDraft` |
| 场景块 / 场景 module | 现有 `SceneBlockList` | 有 `module_key` 查注册表；不认识时走它自带的降级卡 |
| `handoff` / `text` 块（无 module_key） | v2 转人工卡 / v2 正文块 | 这两类由平台自己画，v2 换成自己的排版 |
| 未知 kind | `ChatV2UnsupportedBlock` | 明确写「暂不支持展示的卡片类型：xxx」并附后端 `fallback_text`，不静默丢弃 |
| 系统消息 | `.cv2-system` | 发丝线夹一句；含「已停止生成」 |
| 调度路由通知 | `.cv2-dispatch` | 「路由 · 已转交给 X」独立一行，不算答案；同轮去重逻辑沿用旧版 |
| 排队消息 | 虚线用户气泡 + 删除按钮 | `chat.removeQueuedTurn` |
| 人工接管回复 | 助手侧卡片 +「人工回复」标签 | 数据仍是 `user` 角色（`metadata.human_reply`），展示在员工一侧 |
| 其他角色（`tool`） | 回退现有 `MessageBubble` | 兜底路径，`legacyRender()` 已带齐旧组件所需字段 |

## 审批策略

**绝不向用户请求审批。** 消息区没有审批卡、没有「同意 / 拒绝 / 继续」按钮，
执行过程卡只展示进度与耗时，员工到需要继续的节点会自动继续。`ChatV2MessageList.test.tsx`
里有一条回归用例专门断言普通答案里不存在确认/同意/审批按钮。

## 文件

- `ChatV2MessageList.tsx`：列表、每条消息的视图计算（轨迹过滤、表单过期判定、
  引用编号、草案忽略、路由去重）与用户/助手卡片。
- `ChatV2RunCard.tsx`：执行过程卡 + `traceNeedsLegacyRecord()`。
- `ChatV2Blocks.tsx`：引用、产物容器、转人工卡、场景 text、未知块、用户附件。
- `chatV2-messages.css`：全部规则作用域在 `.chat-v2` 下，令牌 `--cv2-*`（带 fallback），
  不改 `src/styles.css`，不影响旧聊天。
- `ChatV2MessageList.test.tsx`：卡片、步骤/工具行、富轨迹回退、引用、产物、
  错误重试、转人工、表单、草案、未知块、「无审批卡」共 11 条用例。

## 边界

- 只读复用 `chatHelpers.tsx` / `messageBlockSlots.ts` / `chatTypes.ts` 与现有组件，
  不修改 `useChatSession` / `chatHelpers` / `MessageBubble` / 其它共享组件。
- 不改后端、不改管理端页面。
- 消息区不含输入能力与右栏内容（分别由 Composer 与上下文栏任务负责）。