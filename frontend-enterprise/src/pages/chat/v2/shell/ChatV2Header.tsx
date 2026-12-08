import EmployeeAvatar from '@/components/EmployeeAvatar';
import StaffdeckIcon from '@/components/StaffdeckIcon';
import { staffdeckDisplayText } from '@/employee';
import { cn } from '@/lib/utils';

import type { UseChatSession } from '../../useChatSession';

/**
 * v2 顶栏。
 *
 * 对应关系：
 * - `displayedAgent` / `displayedProfile.roleName`：当前数字员工头像、姓名、岗位。
 * - `currentSession.title`：会话标题（无会话时显示「新对话」）。
 * - `currentSession.status` / `currentSessionRunning`：标题下方的状态标签。
 * - `currentSession.user_display_name` / `auth.user.id`：他人会话的「xx 发起」徽标。
 * - `openRename`：重命名（仅真实会话、且非历史团队会话时出现）。
 * - `handoffs.length` / `openHandoffInbox`：既有「待回答」人工协作入口。
 * - `openGallery`：数字员工广场。
 * - `onToggleContext`：展开/收起右栏「工作单」；窄屏时打开右栏抽屉。
 *
 * 刻意**不渲染**的按钮：分享、接管、审批 —— 这些在当前 `useChatSession` 里
 * 没有可用 handler（分享是另一条页面链路，审批按产品策略不存在），
 * 按「只在已有 handler 时渲染」的约定，它们不出现在 v2 顶栏，
 * 以免出现点了没反应的假按钮。后续若这些能力接入 hook，再在此处补按钮即可。
 */

export type ChatV2HeaderProps = {
  chat: UseChatSession;
  /** 窄屏菜单按钮：由布局传入；≥961px 时按钮被 CSS 隐藏。 */
  onToggleSidebar?: () => void;
  /** 右栏「工作单」开关：由布局传入。 */
  onToggleContext?: () => void;
  /** 右栏当前是否展开（aria-pressed 用）。 */
  contextOpen?: boolean;
};

/** 会话状态 → 中文标签 + 色调。未知状态不显示标签，避免把内部枚举直接抛给用户。 */
const STATUS_TAGS: Record<string, { label: string; tone: 'run' | 'wait' | 'done' | 'fail' }> = {
  running: { label: '执行中', tone: 'run' },
  executing: { label: '执行中', tone: 'run' },
  handoff: { label: '待回答', tone: 'wait' },
  awaiting_user: { label: '待补充', tone: 'wait' },
  completed: { label: '已完成', tone: 'done' },
  done: { label: '已完成', tone: 'done' },
  failed: { label: '未完成', tone: 'fail' },
};

export default function ChatV2Header({
  chat,
  onToggleSidebar,
  onToggleContext,
  contextOpen = false,
}: ChatV2HeaderProps) {
  const {
    auth,
    currentSession,
    currentSessionRunning,
    displayedAgent,
    displayedProfile,
    handoffs,
    openRename,
    openGallery,
    openHandoffInbox,
  } = chat;

  const roleName = displayedProfile?.roleName || '';
  const employeeName = displayedAgent?.name || '';
  const sessionTitleText = currentSession?.title
    ? staffdeckDisplayText(currentSession.title)
    : currentSession?.id || '新对话';
  // 历史团队会话标题带「团队 xxx · TL 对话」前缀（Team 模块已移除，旧会话仍可打开）。
  const title = currentSession?.team_id
    ? sessionTitleText.replace(/^团队\s*/, '').replace(/\s*·\s*TL 对话$/, '')
    : sessionTitleText;

  const rawStatus = currentSessionRunning ? 'running' : currentSession?.status || '';
  const statusTag = STATUS_TAGS[rawStatus] || null;
  const ownerName = currentSession?.user_display_name
    && currentSession.user_id
    && currentSession.user_id !== auth?.user?.id
    ? currentSession.user_display_name
    : null;
  const pendingHandoffCount = handoffs.length;

  return (
    <header className="cv2-head" data-testid="chat-v2-header">
      {onToggleSidebar && (
        <button
          type="button"
          className="cv2-head__menu"
          onClick={onToggleSidebar}
          title="会话列表"
          aria-label="打开会话栏"
        >
          <StaffdeckIcon name="sidebar-open" size={16} />
        </button>
      )}

      {displayedAgent ? (
        <EmployeeAvatar agent={displayedAgent} size={32} radius={10} />
      ) : (
        <span className="cv2-head__avatar-empty" aria-hidden="true">
          <StaffdeckIcon name="robot" size={17} />
        </span>
      )}

      <div className="cv2-head__titles">
        <div className="cv2-head__title-row">
          <h1 title={title}>{title}</h1>
          {currentSession && !currentSession.team_id && (
            <button
              type="button"
              className="cv2-head__rename"
              onClick={() => openRename(currentSession)}
              title="重命名会话"
              aria-label="重命名会话"
            >
              <StaffdeckIcon name="edit" size={12} />
            </button>
          )}
          {currentSession?.team_id && <span className="cv2-head__badge">群聊</span>}
          {ownerName && <span className="cv2-head__badge">{ownerName} 发起</span>}
        </div>
        <div className="cv2-head__sub">
          {employeeName ? (
            <span className="cv2-head__employee">
              {employeeName}
              {roleName ? ` · ${roleName}` : ''}
            </span>
          ) : (
            <span className="cv2-head__employee">选择一位数字员工，或直接描述你的需求</span>
          )}
          {statusTag && (
            <span className={cn('cv2-head__status', `is-${statusTag.tone}`)}>
              {statusTag.tone === 'run' && <span className="cv2-head__status-dot" aria-hidden="true" />}
              {statusTag.label}
            </span>
          )}
        </div>
      </div>

      <div className="cv2-head__ops">
        {pendingHandoffCount > 0 && (
          <button
            type="button"
            className="cv2-head__btn cv2-head__btn--warn"
            onClick={openHandoffInbox}
            title="有人工待回答的问题"
          >
            <StaffdeckIcon name="inbox" size={14} />
            <span className="cv2-head__btn-label">待回答</span>
            <b className="cv2-head__count">
              {pendingHandoffCount > 99 ? '99+' : pendingHandoffCount}
            </b>
          </button>
        )}

        {onToggleContext && (
          <button
            type="button"
            className="cv2-head__btn"
            onClick={onToggleContext}
            aria-pressed={contextOpen}
            title="展开或收起工作单与上下文"
          >
            <StaffdeckIcon name="file" size={14} />
            <span className="cv2-head__btn-label">工作单</span>
          </button>
        )}

        <button
          type="button"
          className="cv2-head__icon-btn"
          onClick={openGallery}
          title="数字员工广场"
          aria-label="数字员工广场"
        >
          <StaffdeckIcon name="globe" size={16} />
        </button>
      </div>
    </header>
  );
}