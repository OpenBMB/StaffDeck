# v2 外壳（`v2/shell/`）

`?ui=v2` 的三栏外壳：会话栏、顶栏、布局、输入区外框。数据与回调全部来自
既有 `useChatSession`（t1 要求不重写 hook），本目录不新增接口调用、不改旧组件。

## 组合方式（交给 integration）

```tsx
import { ChatV2Layout } from './shell';

<ChatV2Layout chat={chat} context={<ChatContextRailV2 chat={chat} />}>
  <MessageList chat={chat} />
</ChatV2Layout>
```

- `children`：中间列（消息区）。`MessageList` 自带滚动容器，外壳只给一个撑满的槽位。
- `context`：右栏内容（由 context 任务提供）。不传时渲染占位。
- `sidebar` / `header` / `composer`：可选的 slot 覆盖；默认分别是
  `<ChatV2Sidebar />`、`<ChatV2Header />`、`<ComposerDock />`。`composer={null}` 可整体隐藏输入区。
- `showContext={false}`：分享页等不需要右栏的场景直接关掉右栏列。

也可以单独使用 `ChatV2Sidebar` / `ChatV2Header` / `ComposerDock`（都接受同一个 `chat`）。

## 版式

| 区域 | 宽度 | 说明 |
| --- | --- | --- |
| 左栏 | 260px | 品牌/返回管理端、员工切换、新对话、搜索、按时间分组的会话、底部待回答 + 用户 |
| 中列 | 自适应 | 顶栏 56px + 消息区 + 输入区 dock |
| 右栏 | 320px | 由 context 任务填充；顶栏「工作单」按钮可收起（桌面） |

窄屏（≤960px）：左栏与右栏变成抽屉（`position: fixed` + 位移过渡），
顶栏出现菜单按钮，抽屉打开时渲染一层遮罩；Esc 或点遮罩关闭。

## 与 `useChatSession` 的字段对应

| 界面 | 字段 / 方法 |
| --- | --- |
| 会话列表 | `visibleSidebarSessions`（已按员工筛选）、`sessionsLoading` |
| 本地搜索 / 时间分组 | 本地纯函数（`sessionList.ts`），数据仍来自 `visibleSidebarSessions` |
| 当前选中 | `sessionId` |
| 未读红点 | `sessionReadTimes`（`sessionHasUnreadReply`） |
| 员工切换 | `displayedAgent` / `agents` / `dispatcherAgents` → `setSessionAgentFilter` + `openDraftForAgent` |
| 新对话 | `sessionAgentFilter` + `displayedAgent` → `openDraftForAgent`，否则 `openGallery` |
| 打开 / 重命名 / 删除会话 | `openSession` / `openRename` / `requestDelete` |
| 待回答 | `handoffs.length` / `openHandoffInbox` |
| 底部用户 / 返回管理端 | `auth.user`、`logout`、`openAdmin` |
| 顶栏标题 / 状态 | `currentSession.title` / `currentSession.status` / `currentSessionRunning` |
| 顶栏操作 | `openRename`、`openGallery`、`openHandoffInbox`；「工作单」= 布局的右栏开关 |

顶栏**不渲染**分享 / 接管 / 审批按钮：当前 `useChatSession` 没有这些 handler，
按「只在已有 handler 时渲染」的约定不放假按钮。以后接入了再补。

## 审批策略

**绝不向用户请求审批。** 员工执行到需要继续的节点会自动继续；输入区在执行中
只显示「会排入队列 / 会自动继续」的提示条，没有任何确认、批准、审批卡。

## 样式

`chatV2-shell.css`：所有选择器都限定在 `.cv2-shell` / `.cv2-*` 自带类上，
颜色、圆角、阴影使用 `chatV2.css` 的 `--cv2-*` 令牌，不新增全局选择器，
也不影响默认旧版聊天。Radix 下拉菜单被 portal 到 `body`，那部分用 Tailwind
工具类上色（作用域 CSS 够不到 portal）。

## 验证

```bash
# 组件行为（9 条）：会话列表/搜索/回调、顶栏操作、输入区复用、三栏与抽屉
npx vitest run src/pages/chat/v2/shell/chatV2Shell.test.tsx
# 类型 + 生产构建
npm run build
```