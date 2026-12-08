/**
 * v2 外壳入口：集成任务只需要从这里取四个部件，不要再从各自文件深引。
 *
 * ```tsx
 * import { ChatV2Layout, ChatV2Header, ChatV2Sidebar, ComposerDock } from './shell';
 *
 * <ChatV2Layout chat={chat} context={<ChatContextRailV2 chat={chat} />}>
 *   <MessageList chat={chat} />
 * </ChatV2Layout>
 * ```
 *
 * 每个部件都接受同一个 `chat: UseChatSession`（t1 明确要求不重写 hook），
 * 所有数据与回调都来自它；本目录不新增接口调用，也不含任何审批卡/审批流程。
 */

// 样式在这里统一引入（布局组件内部也 import 了一次，打包器会去重），
// 保证只引 `ChatV2Sidebar` 的单元测试也能拿到 v2 外壳样式。
import './chatV2-shell.css';

export { default as ChatV2Layout } from './ChatV2Layout';
export type { ChatV2LayoutProps } from './ChatV2Layout';

export { default as ChatV2Sidebar } from './ChatV2Sidebar';
export type { ChatV2SidebarProps } from './ChatV2Sidebar';

export { default as ChatV2Header } from './ChatV2Header';
export type { ChatV2HeaderProps } from './ChatV2Header';

export { default as ComposerDock } from './ComposerDock';
export type { ComposerDockProps } from './ComposerDock';

export {
  filterSessions,
  groupSessionsByRecency,
  sessionGroupLabel,
  sessionStatusTone,
  sessionSubtitle,
  sessionTimeLabel,
  sessionTitle,
} from './sessionList';
export type { SessionGroup, SessionGroupLabel, SessionStatusTone } from './sessionList';