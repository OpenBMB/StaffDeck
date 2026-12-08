# 对话端 v2（`?ui=v2` 预览）

本目录承载对话工作台的 v2 重构。旧版仍是默认实现；在地址后追加 `?ui=v2` 才会进入 v2：

```
/workspace/chat?ui=v2
/workspace/chat/draft/:draftAgentId?ui=v2
/workspace/chat/:sessionId?ui=v2
```

## 版本选择与预览持久化

`ChatPage.tsx` 只做版本选择：

- 不带 `ui` 参数、且当前标签页没有 v2 记录：渲染 `ChatPageLegacy`，行为与改造前一致。
- `?ui=v2`：渲染 `ChatPageV2`，并把偏好写入 `sessionStorage`
  （key：`chat-ui-v2:preview-mode`）。`useChatSession` 打开/新建会话时会
  `navigate('/workspace/chat/{id}')` 丢掉 query；本标签页凭记录仍保持 v2。
- `?ui=legacy`：清除本标签页的 v2 记录并回到旧版；之后不带参数默认仍是旧版。

用 `sessionStorage` 而不是 `localStorage`：预览偏好只跟随当前标签页，其他标签页
仍保持旧版默认。

## 当前集成状态

`ChatPageV2` 只调用一次 `useChatSession()`，把同一个 `chat` 实例交给：

- **外壳**（`shell/`）：`ChatV2Layout` 提供 260px 会话栏 / 自适应中列 / 320px
  上下文栏；≤960px 时左右栏变为抽屉。`ChatV2Sidebar` 接真实会话、搜索、员工
  切换、重命名/删除与待回答入口；`ChatV2Header` 显示当前员工、会话标题/状态与
  右栏开关；`ComposerDock` 只负责 v2 外框，内部原样复用旧版 `Composer`。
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
- 旧聊天保持默认，v2 通过 `?ui=v2` 进入，`?ui=legacy` 退出。

## 验证

在 worktree 的 `frontend-enterprise` 下运行：

```bash
npm run build
npx vitest run src/pages/chat
```

全量 `npm test` 里的 `GeneralSkillsPage.importPackage.test.tsx` 是仓库既有基线失败
（worktree 与主 checkout 均失败），不作为 v2 的验证门槛。