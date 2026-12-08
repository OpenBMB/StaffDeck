import { useMemo, useState } from 'react';

import BrandLogo from '@/components/BrandLogo';
import LanguageSwitcher from '@/components/LanguageSwitcher';
import EmployeeAvatar from '@/components/EmployeeAvatar';
import StaffdeckIcon from '@/components/StaffdeckIcon';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { employeeProfile } from '@/employee';
import { cn } from '@/lib/utils';
import type { AgentProfileRead, ChatSession } from '@/types';

import { sessionHasUnreadReply } from '../../chatHelpers';
import type { UseChatSession } from '../../useChatSession';
import {
  filterSessions,
  groupSessionsByRecency,
  sessionStatusTone,
  sessionSubtitle,
  sessionTimeLabel,
  sessionTitle,
} from './sessionList';

/**
 * v2 左侧会话栏。
 *
 * 与 `useChatSession` 的字段对应关系（不新增任何数据来源、不新增接口）：
 *
 * | 界面元素            | `UseChatSession` 字段 / 方法                          |
 * | ------------------- | ----------------------------------------------------- |
 * | 会话列表            | `visibleSidebarSessions`（已按员工筛选）               |
 * | 列表骨架            | `sessionsLoading`                                     |
 * | 当前选中            | `sessionId`                                           |
 * | 未读红点            | `sessionReadTimes` + `sessionId`（`sessionHasUnreadReply`） |
 * | 按员工筛选          | `sessionAgentFilter` / `sessionFilterOptions` / `setSessionAgentFilter` |
 * | 打开会话            | `openSession(id)`                                     |
 * | 新建对话            | `openDraftForAgent` / `openGallery`（沿用旧栏口径）     |
 * | 员工切换            | `displayedAgent` / `agents` / `dispatcherAgents`       |
 * | 重命名 / 删除       | `openRename` / `requestDelete`                        |
 * | 待回答入口          | `handoffs.length` / `openHandoffInbox`                |
 * | 底部用户            | `auth.user` / `logout`                                |
 * | 返回管理端          | `openAdmin`                                           |
 *
 * 审批策略：本产品绝不向用户请求审批，因此这里没有任何审批入口；
 * 员工执行到需要继续的节点会自动继续（只保留既有的「待回答」人工协作入口）。
 */

export type ChatV2SidebarProps = {
  chat: UseChatSession;
  /** 窄屏抽屉是否展开（≥961px 时由 CSS 忽略该状态，始终常驻）。 */
  open?: boolean;
  /** 关闭抽屉：选中会话、切换员工、点遮罩时调用。 */
  onClose?: () => void;
  className?: string;
};

export default function ChatV2Sidebar({
  chat,
  open = false,
  onClose,
  className,
}: ChatV2SidebarProps) {
  const [query, setQuery] = useState('');
  const {
    auth,
    visibleSidebarSessions,
    sessionsLoading,
    sessionId,
    sessionReadTimes,
    displayedAgent,
    agents,
    dispatcherAgents,
    sessionAgentFilter,
    sessionFilterOptions,
    setSessionAgentFilter,
    openSession,
    openDraftForAgent,
    openGallery,
    openRename,
    requestDelete,
    openHandoffInbox,
    handoffs,
    openAdmin,
    logout,
  } = chat;

  const filteredSessions = useMemo(
    () => filterSessions(visibleSidebarSessions, query),
    [visibleSidebarSessions, query],
  );
  const groups = useMemo(() => groupSessionsByRecency(filteredSessions), [filteredSessions]);
  const showSkeleton = sessionsLoading && visibleSidebarSessions.length === 0;
  const pendingHandoffCount = handoffs.length;
  const user = auth?.user || null;

  // 切换员工 = 对他开一个新草稿：当前会话属于上一位员工，就地续写会串味
  //（与 `ChatPageLegacy` 的 `onSwitchAgent` 完全同一个口径）。
  function switchAgent(agent: AgentProfileRead) {
    setSessionAgentFilter(agent.id);
    openDraftForAgent(agent.id);
    onClose?.();
  }

  function startNewChat() {
    const selectedAgent = sessionAgentFilter === 'all'
      ? displayedAgent
      : agents.find((agent) => agent.id === sessionAgentFilter) || null;
    if (selectedAgent) openDraftForAgent(selectedAgent.id);
    else openGallery();
    onClose?.();
  }

  function openSessionAndClose(id: string) {
    openSession(id);
    onClose?.();
  }

  const currentFilter = sessionFilterOptions.find((option) => option.value === sessionAgentFilter)
    || sessionFilterOptions[0];
  const [filterName, filterCount] = currentFilter
    ? currentFilter.label.split('·').map((part) => part.trim())
    : ['全部会话', ''];

  const switchableAgents = agents.filter((agent) => !agent.is_overall);
  const switchableDispatchers = dispatcherAgents.filter((agent) => !agent.is_overall);

  return (
    <aside
      className={cn('cv2-sidebar', open && 'is-open', className)}
      aria-label="会话栏"
      data-testid="chat-v2-sidebar"
    >
      <div className="cv2-sidebar__brand">
        <BrandLogo markSize={20} className="cv2-sidebar__logo" />
        <button
          type="button"
          className="cv2-sidebar__brand-btn"
          onClick={openAdmin}
          title="返回管理端"
          aria-label="返回管理端"
        >
          <StaffdeckIcon name="grid" size={15} />
        </button>
        {onClose && (
          <button
            type="button"
            className="cv2-sidebar__brand-btn cv2-sidebar__close"
            onClick={onClose}
            title="关闭会话栏"
            aria-label="关闭会话栏"
          >
            <StaffdeckIcon name="close" size={15} />
          </button>
        )}
      </div>

      {/* 员工切换：主入口。当前员工头像/姓名/岗位来自 `displayedAgent` + `displayedProfile`。 */}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button type="button" className="cv2-switch" aria-label="切换数字员工">
            {displayedAgent ? (
              <EmployeeAvatar agent={displayedAgent} size={30} radius={9} />
            ) : (
              <span className="cv2-switch__placeholder" aria-hidden="true">
                <StaffdeckIcon name="robot" size={16} />
              </span>
            )}
            <span className="cv2-switch__copy">
              <span className="cv2-switch__name">
                {displayedAgent?.name || '选择数字员工'}
                {displayedAgent && <span className="cv2-switch__dot" aria-hidden="true" />}
              </span>
              <span className="cv2-switch__meta">
                {displayedAgent
                  ? employeeProfile(displayedAgent).roleName
                  : '从广场挑一位同事开始'}
              </span>
            </span>
            <StaffdeckIcon name="arrow" size={13} style={{ transform: 'rotate(90deg)' }} />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="start"
          sideOffset={6}
          className="max-h-[380px] min-w-[248px] overflow-y-auto rounded-[12px] border border-[#e4e7ec] bg-white p-[5px] shadow-[0_12px_32px_rgba(28,40,64,0.16)]"
        >
          {switchableAgents.length > 0 && (
            <DropdownMenuLabel className="px-[8px] py-[5px] text-[11px] font-normal text-[#9fa1a7]">
              数字员工
            </DropdownMenuLabel>
          )}
          {switchableAgents.map((agent) => (
            <DropdownMenuItem
              key={agent.id}
              onSelect={() => switchAgent(agent)}
              className="flex cursor-pointer items-center gap-[9px] rounded-[9px] px-[8px] py-[7px] text-[13px] text-[#1c1d1f] focus:bg-[#f4f5f6]"
            >
              <EmployeeAvatar agent={agent} size={24} radius={7} />
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate">{agent.name}</span>
                <span className="truncate text-[11px] text-[#8f99a8]">
                  {employeeProfile(agent).roleName}
                </span>
              </span>
              {displayedAgent?.id === agent.id && <StaffdeckIcon name="check" size={14} />}
            </DropdownMenuItem>
          ))}

          {switchableDispatchers.length > 0 && (
            <>
              <DropdownMenuSeparator className="my-[4px] h-px bg-[#eef0f2]" />
              <DropdownMenuLabel className="px-[8px] py-[5px] text-[11px] font-normal text-[#9fa1a7]">
                多智能体
              </DropdownMenuLabel>
              {switchableDispatchers.map((agent) => (
                <DropdownMenuItem
                  key={agent.id}
                  onSelect={() => switchAgent(agent)}
                  className="flex cursor-pointer items-center gap-[9px] rounded-[9px] px-[8px] py-[7px] text-[13px] text-[#1c1d1f] focus:bg-[#f4f5f6]"
                >
                  <EmployeeAvatar agent={agent} size={24} radius={7} />
                  <span className="min-w-0 flex-1 truncate">{agent.name}</span>
                  {displayedAgent?.id === agent.id && <StaffdeckIcon name="check" size={14} />}
                </DropdownMenuItem>
              ))}
            </>
          )}

          <DropdownMenuSeparator className="my-[4px] h-px bg-[#eef0f2]" />
          <DropdownMenuItem
            onSelect={openGallery}
            className="flex cursor-pointer items-center gap-[9px] rounded-[9px] px-[8px] py-[7px] text-[13px] text-[#505967] focus:bg-[#f4f5f6]"
          >
            {/* 菜单内容被 Radix portal 到 body，作用域 CSS 够不到，这里用工具类上色。 */}
            <span
              className="inline-grid size-[22px] shrink-0 place-items-center rounded-[7px] bg-[#eef4ff] text-[#266df0]"
              aria-hidden="true"
            >
              <StaffdeckIcon name="globe" size={14} />
            </span>
            数字员工广场
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>

      <button type="button" className="cv2-sidebar__new" onClick={startNewChat}>
        <StaffdeckIcon name="plus" size={15} />
        新对话
      </button>

      {/* 当前只有会话数据可搜；工作单没有对应接口，不写进 placeholder。 */}
      <div className="cv2-search">
        <StaffdeckIcon name="search" size={14} className="cv2-search__icon" />
        <input
          className="cv2-search__input"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="搜索对话"
          aria-label="搜索对话"
          type="search"
          autoComplete="off"
        />
        {query && (
          <button
            type="button"
            className="cv2-search__clear"
            onClick={() => setQuery('')}
            aria-label="清空搜索"
          >
            <StaffdeckIcon name="close" size={11} />
          </button>
        )}
      </div>

      <div className="cv2-sessions" data-testid="chat-v2-session-list">
        <div className="cv2-sessions__head">
          <span className="cv2-sessions__title">会话</span>
          {sessionFilterOptions.length > 1 && (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button type="button" className="cv2-sessions__filter" aria-label="筛选会话">
                  <span className="cv2-sessions__filter-name">{filterName}</span>
                  {filterCount && <span className="cv2-sessions__filter-count">{filterCount}</span>}
                  <StaffdeckIcon name="arrow" size={11} style={{ transform: 'rotate(90deg)' }} />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent
                align="end"
                sideOffset={6}
                className="max-h-[320px] min-w-[188px] overflow-y-auto rounded-[12px] border border-[#e4e7ec] bg-white p-[5px] shadow-[0_12px_32px_rgba(28,40,64,0.16)]"
              >
                {sessionFilterOptions.map((option) => {
                  const [optionName, optionCount] = option.label
                    .split('·')
                    .map((part) => part.trim());
                  const active = option.value === sessionAgentFilter;
                  return (
                    <DropdownMenuItem
                      key={option.value}
                      data-active={active}
                      onSelect={() => setSessionAgentFilter(option.value)}
                      className={cn(
                        'flex cursor-pointer items-center gap-[6px] rounded-[9px] px-[8px] py-[6px] text-[12.5px] focus:bg-[#f4f5f6]',
                        active ? 'bg-[#f4f5f6] text-[#1c1d1f]' : 'text-[#505967]',
                      )}
                    >
                      <span className="truncate">{optionName}</span>
                      {optionCount && (
                        <span className="ml-auto shrink-0 text-[11px] tabular-nums text-[#9fa1a7]">
                          {optionCount}
                        </span>
                      )}
                    </DropdownMenuItem>
                  );
                })}
              </DropdownMenuContent>
            </DropdownMenu>
          )}
        </div>

        <div className="cv2-sessions__list">
          {showSkeleton ? (
            <div className="cv2-sessions__skeleton" aria-hidden="true">
              {[0, 1, 2, 3, 4].map((key) => (
                <span className="cv2-session-skeleton" key={key} />
              ))}
            </div>
          ) : groups.length === 0 ? (
            <p className="cv2-sessions__empty">
              {query.trim() ? '没有匹配的对话' : '暂无历史会话'}
            </p>
          ) : (
            groups.map((group) => (
              <section className="cv2-session-group" key={group.label}>
                <p className="cv2-session-group__label">{group.label}</p>
                {group.sessions.map((session) => (
                  <SessionRow
                    key={session.id}
                    session={session}
                    active={session.id === sessionId}
                    unread={sessionHasUnreadReply(session, sessionReadTimes, sessionId)}
                    onOpen={openSessionAndClose}
                    onRename={openRename}
                    onDelete={requestDelete}
                  />
                ))}
              </section>
            ))
          )}
        </div>
      </div>

      <div className="cv2-sidebar__foot">
        <div className="cv2-sidebar__lang">
          <LanguageSwitcher />
        </div>
        <button
          type="button"
          className="cv2-inbox"
          onClick={openHandoffInbox}
          aria-label={pendingHandoffCount > 0 ? `待回答 ${pendingHandoffCount}` : '待回答'}
        >
          <StaffdeckIcon name="inbox" size={15} />
          <span>待回答</span>
          {pendingHandoffCount > 0 && (
            <b className="cv2-inbox__count">
              {pendingHandoffCount > 99 ? '99+' : pendingHandoffCount}
            </b>
          )}
        </button>

        {user && (
          <div className="cv2-user">
            <span className="cv2-user__avatar" aria-hidden="true">
              {user.avatar_url ? <img src={user.avatar_url} alt="" /> : (user.display_name || user.username || '我').slice(0, 1)}
            </span>
            <span className="cv2-user__copy">
              <b>{user.display_name || user.username || '当前用户'}</b>
              <span>{user.department || (user.role === 'admin' ? '管理员' : '成员')}</span>
            </span>
            <button
              type="button"
              className="cv2-user__logout"
              onClick={logout}
              title="退出登录"
              aria-label="退出登录"
            >
              <StaffdeckIcon name="logout" size={14} />
            </button>
          </div>
        )}
      </div>
    </aside>
  );
}

/** 单条会话：左侧状态点、标题 + 最近回复、右侧时间；悬停露出重命名/删除。 */
function SessionRow({
  session,
  active,
  unread,
  onOpen,
  onRename,
  onDelete,
}: {
  session: ChatSession;
  active: boolean;
  unread: boolean;
  onOpen: (id: string) => void;
  onRename: (session: ChatSession) => void;
  onDelete: (session: ChatSession) => void;
}) {
  const tone = sessionStatusTone(session, unread);
  const time = sessionTimeLabel(session);
  // 历史团队会话只读（与旧栏一致）：不给重命名/删除入口。
  const canManage = !session.team_id;
  const title = sessionTitle(session);

  function handleOpen() {
    onOpen(session.id);
  }

  return (
    <div
      role="button"
      tabIndex={0}
      onClick={handleOpen}
      onKeyDown={(event) => {
        // 行内还有重命名/删除按钮：在子按钮上按 Enter/Space 时，keydown 会冒泡到
        // 这一层。只处理行自身获得焦点的情况，否则键盘用户会「打开重命名 + 跳会话」
        // 同时发生。
        if (event.target !== event.currentTarget) return;
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          handleOpen();
        }
      }}
      className={cn(
        'cv2-session',
        active && 'is-active',
        tone === 'running' && 'is-running',
        unread && 'is-unread',
      )}
      aria-current={active ? 'page' : undefined}
      title={title}
    >
      <span className="cv2-session__dot" aria-hidden="true" />
      <span className="cv2-session__copy">
        <span className="cv2-session__title">{title}</span>
        <span className="cv2-session__meta">
          {session.team_id ? '历史群聊 · ' : ''}
          {sessionSubtitle(session)}
        </span>
      </span>
      {time && <span className="cv2-session__time">{time}</span>}
      {canManage && (
        <span className="cv2-session__actions">
          <button
            type="button"
            className="cv2-session__action"
            title="重命名"
            aria-label={`重命名会话 ${title}`}
            onClick={(event) => {
              event.stopPropagation();
              onRename(session);
            }}
          >
            <StaffdeckIcon name="edit" size={12} />
          </button>
          <button
            type="button"
            className="cv2-session__action cv2-session__action--danger"
            title="删除"
            aria-label={`删除会话 ${title}`}
            onClick={(event) => {
              event.stopPropagation();
              onDelete(session);
            }}
          >
            <StaffdeckIcon name="trash" size={12} />
          </button>
        </span>
      )}
    </div>
  );
}