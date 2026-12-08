# 对话端 v2（默认实现）

本目录承载对话工作台的 v2 实现。现在 `/workspace/chat` 默认进入 v2；旧版仅作为显式回退：

```
/workspace/chat                 # 默认 v2
/workspace/chat?ui=legacy       # 回退旧版（当前标签页记住该偏好）
/workspace/chat?ui=v2           # 显式回到 v2
```

## 版本选择与预览持久化

`ChatPage.tsx` 只做版本选择：

- 不带 `ui` 参数：渲染 `ChatPageV2`。
- `?ui=legacy`：渲染 `ChatPageLegacy`，并把 `legacy` 写入 `sessionStorage`
  （key：`chat-ui-v2:preview-mode`）；路由改写/刷新后本标签页仍保持旧版。
- `?ui=v2`：回到 v2 并清除 legacy 偏好。

用 `sessionStorage` 而不是 `localStorage`：回退偏好只跟随当前标签页。

## 当前集成状态

`ChatPageV2` 只调用一次 `useChatSession()`，把同一个 `chat` 实例交给：

- **外壳**（`shell/`）：`ChatV2Layout` 提供 260px 会话栏 / 自适应中列 / 320px
  上下文栏；≤960px 时左右栏变为抽屉。`ChatV2Sidebar` 接真实会话、搜索、员工
  切换、重命名/删除与待回答入口；`ChatV2Header` 显示当前员工、会话标题/状态与
  右栏开关；`ComposerDock` 使用 `Composer variant="v2"`：同一套状态/发送/附件/
  斜杠逻辑，但全新的 v2 markup（附件 / 联网 / 模型：自动 / 30px 发送键）。
- **消息区**（`messages/`）：`ChatV2MessageList` 渲染用户气泡、助手工作卡、执行
  步骤、引用、产物、异常、转人工状态、表单与未知块降级；用户附件图片走页面内
  弹窗，文件走既有鉴权下载接口，不会用 `data:` URL 顶层导航。
- **上下文右栏**（`context/`）：`ChatV2ContextRail` 提供「工作单 / 依据 / 产物」
  三个 tab，数据只读 `chat`，不发请求。
- **既有对话框**：重命名、删除、待回答、引用详情与模型配置继续复用旧版
  `ChatDialogs`。

样式全部作用域在 `.chat-v2` / `.cv2-*` 下，令牌统一 `--cv2-*`；不修改
`src/styles.css` 的全局令牌，也不影响默认旧聊天。v2 根样式刻意不在
`.chat-v2` 下写未分层的通用 `button/input/textarea` reset，避免覆盖 Tailwind
utilities（例如 Composer 发送按钮的 `text-white`）和 Markdown 的段落间距。

## 审批策略

**绝不向用户请求审批。** 员工执行到需要继续的节点会自动继续，不阻塞等待确认。
因此 v2 不包含人工审批卡、审批按钮或审批接口；只保留既有「待回答」人工协作入口。

## 边界

- 不改后端，不改管理端页面。
- 不新增依赖。
- v2 是默认；`?ui=legacy` 可回退。
- i18n：v2 文案走 `en.json` 词典，语言切换在会话栏底部 / 分享页顶栏。
- 错误：页面 ErrorBoundary、离线提示、消息错误卡与分享链接重试。

## 验证

在 worktree 的 `frontend-enterprise` 下运行：

```bash
npm run build
npx vitest run src/pages/chat
```

`GeneralSkillsPage.importPackage.test.tsx` 的时序竞态已在本分支修复（waitFor 等 value 落定）。