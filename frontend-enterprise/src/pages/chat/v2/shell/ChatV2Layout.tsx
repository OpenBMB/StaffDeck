import { type ReactNode, useEffect, useState } from 'react';

import { cn } from '@/lib/utils';

// t1 提供的 v2 设计令牌（`--cv2-*`）与根容器样式。重复 import 会被打包器去重；
// 这里只是为了「单独渲染 shell 时也有令牌」，不会修改那份文件。
import '../chatV2.css';
import './chatV2-shell.css';

import type { UseChatSession } from '../../useChatSession';
import ChatV2Header from './ChatV2Header';
import ChatV2Sidebar from './ChatV2Sidebar';
import ComposerDock from './ComposerDock';

/**
 * v2 三栏外壳。
 *
 * 桌面（≥961px）：左 260px 会话栏 / 中间自适应 / 右 320px 上下文栏；
 * 窄屏（≤960px）：左右两栏变成抽屉，由顶栏按钮开合，配一层遮罩。
 *
 * 只负责「壳 + 布局 + 抽屉状态」，中间消息区、右栏内容、顶栏与输入区都可以
 * 用 props 覆盖，方便集成任务按顺序拼装：
 *
 * ```tsx
 * <ChatV2Layout chat={chat} context={<ChatContextRailV2 chat={chat} />}>
 *   <MessageList chat={chat} />
 * </ChatV2Layout>
 * ```
 */

export type ChatV2LayoutProps = {
  chat: UseChatSession;
  /** 中间列内容（消息区）。 */
  children?: ReactNode;
  /** 会话栏 slot；缺省渲染 `<ChatV2Sidebar />`。 */
  sidebar?: ReactNode;
  /** 顶栏 slot；缺省渲染 `<ChatV2Header />`（并接好抽屉开合）。 */
  header?: ReactNode;
  /** 输入区 slot；缺省渲染 `<ComposerDock />`，传 `null` 可完全隐藏。 */
  composer?: ReactNode;
  /** 右栏内容 slot；缺省渲染占位。 */
  context?: ReactNode;
  /** 顶部提示条（离线 / 连接状态等）。 */
  banner?: ReactNode;
  /** 是否显示右栏（分享页等不需要上下文的场景可关掉）。 */
  showContext?: boolean;
  className?: string;
};

/** 桌面/窄屏断点，与 CSS 的 `max-width: 960px` 保持一致。 */
const COMPACT_QUERY = '(max-width: 960px)';

function useCompactViewport(): boolean {
  const [compact, setCompact] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
    return window.matchMedia(COMPACT_QUERY).matches;
  });

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia(COMPACT_QUERY);
    const onChange = (event: MediaQueryListEvent) => setCompact(event.matches);
    // 旧浏览器只有 addListener，这里做一次能力探测，避免预览入口直接抛错。
    if (typeof query.addEventListener === 'function') {
      query.addEventListener('change', onChange);
      return () => query.removeEventListener('change', onChange);
    }
    query.addListener(onChange);
    return () => query.removeListener(onChange);
  }, []);

  return compact;
}

export default function ChatV2Layout({
  chat,
  children,
  sidebar,
  header,
  composer,
  context,
  banner,
  showContext = true,
  className,
}: ChatV2LayoutProps) {
  const compact = useCompactViewport();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [contextOpen, setContextOpen] = useState(false);
  // 桌面端右栏的显隐（窄屏交给抽屉）。初值 true：三栏是 v2 的默认版式。
  const [contextVisible, setContextVisible] = useState(true);

  // 回到桌面宽度时把抽屉状态收回去，避免下次进窄屏时「凭空打开」。
  useEffect(() => {
    if (!compact) {
      setSidebarOpen(false);
      setContextOpen(false);
    }
  }, [compact]);

  const drawerVisible = compact && (sidebarOpen || contextOpen);

  function closeDrawers() {
    setSidebarOpen(false);
    setContextOpen(false);
  }

  function toggleSidebar() {
    setContextOpen(false);
    setSidebarOpen((current) => !current);
  }

  function toggleContext() {
    if (compact) {
      setSidebarOpen(false);
      setContextOpen((current) => !current);
      return;
    }
    // 桌面端：真的收起/展开右栏，让中间列接管宽度 —— 否则「工作单」会变成
    // 点了没反应的假按钮。
    setContextVisible((current) => !current);
  }

  // Esc 关闭抽屉（只在窄屏、且有抽屉打开时接管）。
  useEffect(() => {
    if (!drawerVisible) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeDrawers();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [drawerVisible]);

  return (
    <div
      className={cn('chat-v2', 'cv2-shell', className)}
      data-testid="chat-v2-shell"
      data-compact={compact ? 'true' : 'false'}
    >
      {drawerVisible && (
        <button
          type="button"
          className="cv2-shell__scrim"
          onClick={closeDrawers}
          aria-label="关闭浮层"
        />
      )}

      {sidebar ?? (
        <ChatV2Sidebar chat={chat} open={compact && sidebarOpen} onClose={closeDrawers} />
      )}

      <main className="cv2-shell__main">
        {header ?? (
          <ChatV2Header
            chat={chat}
            onToggleSidebar={toggleSidebar}
            onToggleContext={showContext ? toggleContext : undefined}
            contextOpen={compact ? contextOpen : contextVisible}
          />
        )}

        {banner}

        {/* 消息区（`MessageList` 自带滚动容器），这里只给一个可撑满的槽位。 */}
        <div className="cv2-shell__body">{children}</div>

        {composer === null ? null : (composer ?? <ComposerDock chat={chat} />)}
      </main>

      {showContext && (compact || contextVisible) && (
        <aside
          className={cn('cv2-context', compact && contextOpen && 'is-open')}
          aria-label="上下文右栏"
          data-testid="chat-v2-context"
        >
          {compact && (
            <button
              type="button"
              className="cv2-context__close"
              onClick={closeDrawers}
              title="关闭上下文"
              aria-label="关闭上下文"
            >
              ×
            </button>
          )}
          <div className="cv2-context__body">
            {context ?? (
              <div className="cv2-context__empty">
                <p>上下文右栏</p>
                <span>工作单、依据与产物由集成任务接入；这里不请求任何接口。</span>
              </div>
            )}
          </div>
        </aside>
      )}
    </div>
  );
}