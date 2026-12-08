import { Fragment, type ReactNode } from 'react';

import EmployeeAvatar from '@/components/EmployeeAvatar';
import StaffdeckIcon from '@/components/StaffdeckIcon';
import SceneBlockList from '@/scenes/SceneBlockList';
import type { SceneUiBlock } from '@/scenes/types';
import { employeeDisplayName, staffdeckDisplayText } from '@/employee';
import { formatClientClock, parseBackendDateTime } from '@/lib/timezone';
import type {
  ChatAttachmentRead,
  ChatMessage,
  HarnessWorkspaceArtifact,
  KnowledgeCitation,
  ScheduledTaskDraftRead,
  ScheduledTaskRead,
} from '@/types';

import {
  CHAT_TRACE_RECOVERY_WINDOW_MS,
  MarkdownMessage,
  a2uiFormForMessage,
  buildTurnAliasMap,
  canRateMessage,
  canonicalMessageTurnId,
  createdScheduledTaskForMessage,
  dispatchNoticeInfo,
  harnessWorkspaceArtifacts,
  isDispatchNotice,
  isScheduledTaskPrompt,
  knowledgeCitations,
  messageAttachments,
  messageVisibleContent,
  normalizeMessageText,
  parseA2UIForm,
  pendingTraceLabel,
  placeQueuedMessagesLast,
  scheduledDraftForMessage,
  traceDetails,
  traceLineAllowed,
  traceSummary,
  uiBlocksForMessage,
} from '../../chatHelpers';
import type { A2UIBlock, A2UIForm, TraceLine } from '../../chatTypes';
import {
  isSceneBlock,
  normalizeFormData,
  sceneIdOf,
  splitBlocksByMountSlot,
  toSceneBlock,
} from '../../messageBlockSlots';
import type { UseChatSession } from '../../useChatSession';
import ExecutionRecord from '../../components/ExecutionRecord';
import MessageBubble, { dispatchAnswerInfo, sceneFormForSubmit } from '../../components/MessageBubble';
import type { MessageRender } from '../../components/MessageBubble';
import ScheduledDraftCard from '../../components/ScheduledDraftCard';
import SlashCommandChip from '../../components/SlashCommandChip';
import SlotFormCard from '../../components/SlotFormCard';
import { slashCommandMessage } from '../../slashCommands';
import ChatV2RunCard, { traceNeedsLegacyRecord } from './ChatV2RunCard';
import {
  ChatV2Artifacts,
  ChatV2Attachments,
  ChatV2Citations,
  ChatV2HandoffAction,
  ChatV2HandoffCard,
  ChatV2SceneText,
  ChatV2UnsupportedBlock,
} from './ChatV2Blocks';
import './chatV2-messages.css';

/**
 * 对话端 v2 消息区（默认入口）。
 *
 * ## 数据来源
 *
 * 只读 `chat: UseChatSession`：消息、轨迹、引用、产物、表单、草案、待回答入口
 * 全部来自 hook；本目录**不发任何请求**（唯一的网络动作是复用
 * `HarnessArtifactDownloads` 的用户点击下载）。
 *
 * ## 版式（设计稿 `.msg-user` / `.msg-ai` / `.msg-card`）
 *
 * - 用户消息：蓝底气泡，右对齐，气泡下方一行「你 · 时间」；
 * - 助手消息：头像 + 姓名/岗位/时间 + **白色工作卡**；执行过程、正文、
 *   引用、产物、表单、草案、可点动作都挂在这张卡里；
 * - 系统消息：发丝线夹一句的居中提示。
 *
 * ## 块类型覆盖与回退（详见本目录 README.md）
 *
 * | 块 | 处理 |
 * |---|---|
 * | 正文 | `MarkdownMessage` |
 * | 执行过程 | `ChatV2RunCard`（步骤 + 耗时 + 工具行）|
 * | 富轨迹（MCP App / 代码 / 输出）| 整轮回退 `ExecutionRecord` |
 * | 引用 | `ChatV2Citations`（编号 chip + 来源）|
 * | 产物 | v2 容器 + 现有 `HarnessArtifactDownloads`（下载/打包/预览）|
 * | 错误 / 重试 | `ChatV2ErrorCard` → 重发上一条提问 |
 * | 转人工 | `ChatV2HandoffCard`（只读状态卡，去待回答处理）|
 * | A2UI 表单 | 现有 `SlotFormCard` + `chat.submitSlotForm` |
 * | 定时任务草案 | 现有 `ScheduledDraftCard` + `chat.confirmScheduledTask` |
 * | 建议动作 | v2 动作按钮 → `chat.sendQuickText` |
 * | 场景块 / 场景 module | 现有 `SceneBlockList`（注册表 / 兜底卡）|
 * | 未知 kind | `ChatV2UnsupportedBlock`（明确标注，不静默丢弃）|
 * | 无法覆盖的整条消息 | 回退现有 `MessageBubble` |
 *
 * ## 审批策略
 *
 * **绝不向用户请求审批。** 消息区没有审批卡、没有「同意/拒绝/继续」按钮；
 * 员工执行到需要继续的节点会自动继续。执行过程卡只展示，不阻塞。
 */

export type ChatV2TraceView = {
  turnId: string;
  summary: { text: string; state: TraceLine['state'] };
  details: TraceLine[];
  expanded: boolean;
  /** 本轮是否仍在执行（决定耗时是否实时跳动）。 */
  active: boolean;
  startedAt: number;
  completedAt?: number;
  durationMs?: number;
  firstTokenMs?: number;
};

export type ChatV2MessageView = {
  item: ChatMessage;
  dayLabel: string;
  visibleContent: string;
  trace: ChatV2TraceView | null;
  pendingStatus: string;
  citations: KnowledgeCitation[];
  attachments: ChatAttachmentRead[];
  artifacts: HarnessWorkspaceArtifact[];
  headBlocks: A2UIBlock[];
  bodyBlocks: A2UIBlock[];
  belowBlocks: A2UIBlock[];
  tailBlocks: A2UIBlock[];
  slotForm: A2UIForm | null;
  scheduledDraft: ScheduledTaskDraftRead | null;
  createdTask?: ScheduledTaskRead;
  scheduledTaskPrompt: boolean;
  dispatchInfo: ReturnType<typeof dispatchAnswerInfo>;
  retryText: string;
  statusOnly: boolean;
  humanReply: boolean;
  queued: boolean;
};

export type ChatV2MessageListProps = {
  chat: UseChatSession;
  /** 空态（集成任务可传自己的空态；缺省为一句 v2 占位说明）。 */
  emptyState?: ReactNode;
  /**
   * 整条消息的兜底渲染器。
   *
   * 默认回退到现有 `MessageBubble`（tool 角色、以及任何本目录不覆盖的兜底）。
   * 集成层若要换成别的实现，可以在这里注入。
   */
  renderFallback?: (view: ChatV2MessageView) => ReactNode;
};

/** 日期分隔文案：今天 / 昨天 / 11月8日 / 2025年11月8日（跨年才带年份）。 */
function dayKey(iso: string | undefined): string {
  if (!iso) return '';
  const date = parseBackendDateTime(iso);
  if (Number.isNaN(date.getTime())) return '';
  return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
}

function dayLabel(iso: string): string {
  const date = parseBackendDateTime(iso);
  if (Number.isNaN(date.getTime())) return '';
  const today = new Date();
  const startOfDay = (value: Date) => (
    new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime()
  );
  const diffDays = Math.round((startOfDay(today) - startOfDay(date)) / 86_400_000);
  if (diffDays === 0) return '今天';
  if (diffDays === 1) return '昨天';
  const stamp = `${date.getMonth() + 1}月${date.getDate()}日`;
  return date.getFullYear() === today.getFullYear() ? stamp : `${date.getFullYear()}年${stamp}`;
}

function messageClock(iso: string | undefined): string {
  return formatClientClock(iso);
}

/** 找这条消息之前最近一条**真正发出去**的用户提问（重试用）。 */
function retryTextFor(messages: ChatMessage[], index: number): string {
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    const candidate = messages[cursor];
    if (candidate.role !== 'user') continue;
    if (candidate.metadata?.queued === true) continue;
    // 表单提交那条用户消息的可读文本不含结构化取值，重发它会丢槽位；不给重试入口。
    if (candidate.metadata?.slot_submission) return '';
    const text = (candidate.content || '').trim();
    if (text) return text;
  }
  return '';
}

function buildMessageView(
  chat: UseChatSession,
  messages: ChatMessage[],
  index: number,
  turnsWithDispatchNotice: Set<string>,
  aliasMap: Map<string, string>,
): ChatV2MessageView | null {
  const item = messages[index];
  const { turnTraceRef, currentStream, runningTurn, uiConfig, isCurrentStreamingTrace } = chat;
  const turnId = item.turnId || item.id;
  const fallbackTraceId = item.role === 'assistant' && item.isStreaming
    ? (currentStream?.turnId || runningTurn?.turnId || '')
    : '';
  const primaryTrace = item.role === 'assistant' ? turnTraceRef.current.get(turnId) : undefined;
  const fallbackTrace = fallbackTraceId ? turnTraceRef.current.get(fallbackTraceId) : undefined;
  const trace = primaryTrace || fallbackTrace;
  const traceTurnId = primaryTrace ? turnId : (fallbackTrace ? fallbackTraceId : turnId);
  const traceLines = trace?.lines || [];
  const allowedTrace = traceLines.filter((line) => traceLineAllowed(line, uiConfig));
  const traceActive = isCurrentStreamingTrace(traceTurnId, item);
  const pendingLabel = traceActive
    && allowedTrace.length === 0
    && !trace?.completedAt
    && traceLines.some((line) => line.state === 'running')
    ? pendingTraceLabel(traceLines)
    : '';
  const details = traceDetails(allowedTrace);
  const summary = trace && details.length > 0 ? traceSummary(trace, details) : null;
  const summaryForRender = summary && traceActive && !trace?.completedAt
    ? { ...summary, state: 'running' as const }
    : summary;
  const traceOnlyMessage = Boolean(
    item.role === 'assistant' && !normalizeMessageText(item.content) && details.length > 0,
  );
  const latestAssistantTrace = Boolean(
    item.role === 'assistant'
    && details.length > 0
    && !messages.slice(index + 1).some((later) => (
      later.role === 'assistant'
      && Boolean(turnTraceRef.current.get(later.turnId || later.id)?.lines.length)
    )),
  );
  const recentlyStartedTrace = Boolean(
    trace?.startedAt && Date.now() - trace.startedAt <= CHAT_TRACE_RECOVERY_WINDOW_MS,
  );
  const defaultExpanded = Boolean(
    traceActive
    || summaryForRender?.state === 'running'
    || traceOnlyMessage
    || (latestAssistantTrace && recentlyStartedTrace),
  );
  const manuallyCollapsed = chat.collapsedTraceIds.includes(traceTurnId);
  const expanded = Boolean(
    !manuallyCollapsed
    && (chat.expandedTraceIds.includes(traceTurnId) || defaultExpanded),
  );

  const rawVisibleContent = staffdeckDisplayText(
    item.role === 'assistant'
      ? messageVisibleContent(item.content, { hideCitations: chat.hideKnowledgeCitations })
      : item.content,
  );
  const visibleContent = normalizeMessageText(rawVisibleContent) ? rawVisibleContent : '';
  const pendingStatus = pendingLabel && !visibleContent ? pendingLabel : '';

  // A2UI 表单只挂最新一条助手消息（历史表单提交过，重画会诱导重复提交）。
  const laterMessages = messages.slice(index + 1);
  const slotForm = item.role === 'assistant'
    && !laterMessages.some((later) => later.role === 'assistant')
    && !laterMessages.some((later) => Boolean(later.metadata?.slot_submission))
    ? a2uiFormForMessage(item)
    : null;

  /**
   * 一条消息 → 有序块数组（复用 `uiBlocksForMessage`，口径与旧版完全一致）。
   *
   * 三个「只有列表知道」的判定在这里做完：
   * 1. `visibleContent`：引用编号要读正文里的 `[n]`；
   * 2. 已忽略的草案：`dismissedDraftMessageIds`；
   * 3. 过期表单：`slot_form` 只留最新一条助手消息（历史表单不该可提交）。
   */
  const blocks = item.role === 'assistant'
    ? uiBlocksForMessage(item, {
      hideKnowledgeCitations: chat.hideKnowledgeCitations,
      dismissedDraftMessageIds: chat.dismissedDraftMessageIds,
      visibleContent,
    }).filter((block) => (block.kind === 'slot_form' ? Boolean(slotForm) : true))
    : [];

  // 调度入口：答案来自某位同事。同轮已经出现过「路由 · 已转交给 X」气泡时不再重复。
  const dispatchInfo = item.role === 'assistant' ? dispatchForTurn(item, turnsWithDispatchNotice, aliasMap) : null;
  if (dispatchInfo) {
    blocks.unshift({
      kind: 'dispatch',
      data: {
        memberName: dispatchInfo.memberName,
        memberAgentId: dispatchInfo.memberAgentId,
        intent: dispatchInfo.intent,
      },
    });
  }

  const citations = item.role === 'assistant' && !chat.hideKnowledgeCitations
    ? knowledgeCitations(item, visibleContent)
    : [];
  const scheduledTaskPrompt = isScheduledTaskPrompt(item);
  const scheduledDraft = item.role === 'assistant'
    && !chat.dismissedDraftMessageIds.includes(item.id)
    ? scheduledDraftForMessage(item)
    : null;
  const persistedCreatedTask = item.role === 'assistant'
    ? createdScheduledTaskForMessage(item)
    : undefined;
  const attachments = messageAttachments(item);
  const artifacts = item.role === 'assistant' ? harnessWorkspaceArtifacts(item) : [];
  const stoppedStatusOnly = Boolean(
    item.role === 'system'
    && item.id.startsWith('local_interrupt_')
    && visibleContent === '已停止生成',
  );
  const statusOnly = stoppedStatusOnly;
  const showInlineTrace = Boolean(summaryForRender && !stoppedStatusOnly);

  if (
    item.role === 'user'
    && !visibleContent
    && attachments.length === 0
  ) {
    return null;
  }

  if (
    item.role === 'assistant'
    && !visibleContent
    && !showInlineTrace
    && !pendingStatus
    && !statusOnly
    && !scheduledDraft
    && !persistedCreatedTask
    && citations.length === 0
    && attachments.length === 0
    && artifacts.length === 0
    && !slotForm
    && blocks.length === 0
  ) {
    return null;
  }

  const slots = splitBlocksByMountSlot(blocks);

  return {
    item,
    dayLabel: '',
    visibleContent,
    trace: trace && summaryForRender
      ? {
        turnId: traceTurnId,
        summary: summaryForRender,
        details,
        expanded,
        active: traceActive || Boolean(item.isStreaming),
        startedAt: trace.startedAt,
        completedAt: trace.completedAt,
        durationMs: trace.durationMs,
        firstTokenMs: trace.firstTokenMs,
      }
      : null,
    pendingStatus,
    citations,
    attachments,
    artifacts,
    headBlocks: slots.head,
    bodyBlocks: slots.body,
    belowBlocks: slots.below,
    tailBlocks: slots.tail,
    slotForm,
    scheduledDraft,
    createdTask: chat.createdScheduledTasks[item.id] || persistedCreatedTask,
    scheduledTaskPrompt,
    dispatchInfo,
    retryText: item.isError ? retryTextFor(messages, index) : '',
    statusOnly,
    humanReply: item.role === 'user' && Boolean(item.metadata?.human_reply),
    queued: item.role === 'user' && item.metadata?.queued === true,
  };
}

function dispatchForTurn(
  item: ChatMessage,
  turnsWithDispatchNotice: Set<string>,
  aliasMap: Map<string, string>,
): ReturnType<typeof dispatchAnswerInfo> {
  if (item.role !== 'assistant') return null;
  if (turnsWithDispatchNotice.size > 0) {
    const turnId = canonicalMessageTurnId(item, aliasMap);
    if (turnId && turnsWithDispatchNotice.has(turnId)) return null;
  }
  return dispatchAnswerInfo(item);
}

/* --------------------------------------------------------------------------
   列表
   -------------------------------------------------------------------------- */

export function ChatV2MessageList({
  chat,
  emptyState,
  renderFallback,
}: ChatV2MessageListProps) {
  const messages = placeQueuedMessagesLast(chat.displayedMessages);
  const aliasMap = buildTurnAliasMap(messages);
  const turnsWithDispatchNotice = new Set<string>();
  messages.forEach((messageItem) => {
    if (!isDispatchNotice(messageItem)) return;
    const turnId = canonicalMessageTurnId(messageItem, aliasMap);
    if (turnId) turnsWithDispatchNotice.add(turnId);
  });

  const views: ChatV2MessageView[] = [];
  messages.forEach((item, index) => {
    const view = buildMessageView(chat, messages, index, turnsWithDispatchNotice, aliasMap);
    if (!view) return;
    const previous = messages[index - 1];
    const currentDay = dayKey(item.created_at);
    view.dayLabel = !previous || dayKey(previous.created_at) !== currentDay
      ? dayLabel(item.created_at)
      : '';
    views.push(view);
  });

  const sessionDraft = chat.currentScheduledDraft && !chat.hasVisibleMessageScheduledDraft
    ? chat.currentScheduledDraft
    : null;

  return (
    <div
      className="cv2-messages"
      ref={chat.chatMessagesRef}
      onScroll={chat.handleChatMessagesScroll}
    >
      {views.length === 0 ? (
        <div className="cv2-messages__empty">
          {emptyState ?? (
            <p>还没有消息。员工执行到需要继续的节点会自动继续，不会停下来等确认。</p>
          )}
        </div>
      ) : (
        <div className="cv2-messages__inner">
          {views.map((view) => (
            <Fragment key={`${view.item.id}:turn`}>
              {view.dayLabel && (
                <div className="cv2-day" role="separator" aria-label={view.dayLabel}>
                  <span>{view.dayLabel}</span>
                </div>
              )}
              <ChatV2Message chat={chat} view={view} renderFallback={renderFallback} />
            </Fragment>
          ))}
        </div>
      )}

      {/* 会话级草案（不在任何一条消息上）：旧版也是独立一张卡，空态时同样要出现。 */}
      {sessionDraft && (
        <div className="cv2-messages__inner">
          <div className="cv2-draft">
            <ScheduledDraftCard
              draft={sessionDraft}
              createdTask={chat.activeConversationId
                ? chat.createdScheduledTasks[`session:${chat.activeConversationId}`]
                : undefined}
              onConfirm={(nextDraft) => void chat.confirmScheduledTask(nextDraft)}
              onDismiss={() => chat.dismissScheduledTaskDraft()}
            />
          </div>
        </div>
      )}
    </div>
  );
}

export default ChatV2MessageList;

/* --------------------------------------------------------------------------
   单条消息
   -------------------------------------------------------------------------- */

function ChatV2Message({
  chat,
  view,
  renderFallback,
}: {
  chat: UseChatSession;
  view: ChatV2MessageView;
  renderFallback?: (view: ChatV2MessageView) => ReactNode;
}) {
  const { item } = view;

  if (item.role === 'system') {
    if (!view.visibleContent) return null;
    return <div className="cv2-system">{view.visibleContent}</div>;
  }

  // 无法覆盖的整条消息：交给现有 MessageBubble（等价旧版渲染）。
  if (item.role !== 'user' && item.role !== 'assistant') {
    return <>{renderFallback ? renderFallback(view) : <ChatV2LegacyFallback chat={chat} view={view} />}</>;
  }

  if (item.role === 'assistant' && isDispatchNotice(item)) {
    const notice = dispatchNoticeInfo(item);
    return (
      <div className="cv2-dispatch">
        <span className="cv2-dispatch__badge">
          <StaffdeckIcon name="branch" size={11} />
          路由
        </span>
        <span data-i18n-ignore>
          已转交给
          <b className="cv2-dispatch__target">{notice?.memberName || '对应同事'}</b>
        </span>
        {notice?.intent && <span className="cv2-dispatch__intent" data-i18n-ignore>{notice.intent}</span>}
      </div>
    );
  }

  if (view.humanReply) {
    return <ChatV2AssistantCard chat={chat} view={view} humanReply />;
  }

  if (item.role === 'user') {
    return <ChatV2UserBubble chat={chat} view={view} />;
  }

  return <ChatV2AssistantCard chat={chat} view={view} />;
}

function ChatV2LegacyFallback({
  chat,
  view,
}: {
  chat: UseChatSession;
  view: ChatV2MessageView;
}) {
  return <MessageBubble chat={chat} item={view.item} render={legacyRender(view)} />;
}

/** 构造现有 `MessageBubble` 需要的渲染描述（仅用于回退路径）。 */
function legacyRender(view: ChatV2MessageView): MessageRender {
  return {
    traceTurnId: view.trace?.turnId ?? view.item.id,
    summary: view.trace?.summary ?? null,
    details: view.trace?.details ?? [],
    expanded: view.trace?.expanded ?? false,
    showInlineTrace: Boolean(view.trace),
    visibleContent: view.visibleContent,
    citations: view.citations,
    scheduledDraft: view.scheduledDraft,
    createdTask: view.createdTask,
    scheduledTaskPrompt: view.scheduledTaskPrompt,
    attachments: view.attachments,
    harnessArtifacts: view.artifacts,
    statusOnly: view.statusOnly,
    pendingStatus: view.pendingStatus || undefined,
    traceTiming: view.trace
      && (view.trace.completedAt !== undefined
        || view.trace.durationMs !== undefined
        || view.trace.active)
      ? {
        startedAt: view.trace.startedAt,
        completedAt: view.trace.completedAt,
        durationMs: view.trace.durationMs,
        firstTokenMs: view.trace.firstTokenMs,
      }
      : undefined,
    blocks: [...view.headBlocks, ...view.bodyBlocks, ...view.belowBlocks, ...view.tailBlocks],
    slotForm: view.slotForm,
    dispatchInfo: view.dispatchInfo,
  };
}

/* --------------------------------------------------------------------------
   用户气泡
   -------------------------------------------------------------------------- */

function ChatV2UserBubble({ chat, view }: { chat: UseChatSession; view: ChatV2MessageView }) {
  const { item } = view;
  const senderName = (chat.authUser?.display_name || chat.authUser?.username || '你').trim() || '你';
  const clock = messageClock(item.created_at);
  // 手敲 /skill、/sop：命令是元信息，浮在气泡上方；气泡里只留真正的要求文本。
  const sentCommand = slashCommandMessage(view.visibleContent, chat.slashCommands);
  const bubbleText = sentCommand ? sentCommand.requestText : view.visibleContent;

  return (
    <div className="cv2-user">
      <div className="cv2-user__stack">
        {view.queued && (
          <button
            type="button"
            className="cv2-user__remove"
            aria-label="删除排队消息"
            title="删除排队消息（尚未发送）"
            onClick={() => chat.removeQueuedTurn(item.turnId || '')}
          >
            <StaffdeckIcon name="trash" size={13} />
          </button>
        )}
        {sentCommand && (
          <div className="cv2-user__command">
            <SlashCommandChip command={sentCommand.command} />
          </div>
        )}
        <div className={`cv2-user__bubble${view.queued ? ' is-queued' : ''}`}>
          {bubbleText && <span className="cv2-user__text" data-i18n-ignore>{bubbleText}</span>}
          <ChatV2Attachments attachments={view.attachments} sessionId={chat.currentSession?.id} tenantId={chat.tenantId} />
        </div>
        <div className="cv2-user__meta">
          {view.scheduledTaskPrompt && (
            <span className="cv2-tag is-schedule">
              <StaffdeckIcon name="clock" size={11} />
              定时任务
            </span>
          )}
          <span data-i18n-ignore>{senderName}</span>
          {clock && <span aria-hidden>·</span>}
          {clock && (
            <time dateTime={item.created_at} suppressHydrationWarning>{clock}</time>
          )}
        </div>
      </div>
    </div>
  );
}

/* --------------------------------------------------------------------------
   助手工作卡
   -------------------------------------------------------------------------- */

function ChatV2AssistantCard({
  chat,
  view,
  humanReply = false,
}: {
  chat: UseChatSession;
  view: ChatV2MessageView;
  humanReply?: boolean;
}) {
  const { item } = view;
  const agentName = employeeDisplayName(chat.displayedAgent);
  const roleName = chat.displayedProfile?.roleName || '';
  const teamSession = Boolean(chat.currentSession?.team_id);
  const clock = messageClock(item.created_at);
  const canRate = canRateMessage(item) && !humanReply;
  const showFoot = canRate;

  return (
    <div className={`cv2-ai${humanReply ? ' is-human' : ''}`}>
      <EmployeeAvatar
        agent={chat.displayedAgent}
        size={30}
        radius={15}
        className="cv2-ai__avatar"
      />
      <div className="cv2-ai__body">
        <header className="cv2-ai__byline">
          <b data-i18n-ignore>{agentName}</b>
          {roleName && <span className="cv2-ai__role" data-i18n-ignore>{roleName}</span>}
          <span className="cv2-ai__sep" aria-hidden="true" />
          {clock && (
            <time dateTime={item.created_at} suppressHydrationWarning>{clock}</time>
          )}
          {teamSession && !humanReply && <span className="cv2-tag">项目领导</span>}
          {humanReply && (
            <span className="cv2-tag is-human">
              <StaffdeckIcon name="user" size={11} />
              人工回复
            </span>
          )}
        </header>

        <div className={`cv2-card${item.isError ? ' is-error' : ''}`}>
          {view.headBlocks.map((block, index) => {
            if (block.kind !== 'dispatch') return null;
            const memberName = typeof block.data?.memberName === 'string' ? block.data.memberName : '';
            const intent = typeof block.data?.intent === 'string' ? block.data.intent : '';
            if (!memberName) return null;
            return (
              <div className="cv2-dispatch-chip" key={`head:${index}`}>
                <span className="cv2-dispatch-chip__badge">由 {memberName} 回答</span>
                {intent && <span className="cv2-dispatch-chip__intent">{intent}</span>}
              </div>
            );
          })}

          {view.statusOnly ? (
            <div className="cv2-status-only">{view.visibleContent}</div>
          ) : (
            <>
              {view.trace && (
                traceNeedsLegacyRecord(view.trace.details) ? (
                  <ExecutionRecord
                    traceTurnId={view.trace.turnId}
                    summary={view.trace.summary}
                    details={view.trace.details}
                    expanded={view.trace.expanded}
                    onToggle={chat.toggleTrace}
                  />
                ) : (
                  <ChatV2RunCard
                    traceTurnId={view.trace.turnId}
                    summary={view.trace.summary}
                    details={view.trace.details}
                    expanded={view.trace.expanded}
                    onToggle={chat.toggleTrace}
                    active={view.trace.active}
                    startedAt={view.trace.startedAt}
                    completedAt={view.trace.completedAt}
                    durationMs={view.trace.durationMs}
                  />
                )
              )}

              {view.pendingStatus && (
                <div className="cv2-status" role="status" aria-label={view.pendingStatus}>
                  <span className="cv2-status__dot" aria-hidden="true" />
                  <span>{view.pendingStatus}</span>
                </div>
              )}

              {item.isError ? (
                <ChatV2ErrorCard
                  message={view.visibleContent}
                  item={item}
                  retryText={view.retryText}
                  onRetry={() => chat.sendQuickText(view.retryText)}
                />
              ) : view.visibleContent ? (
                <div className="cv2-body" data-i18n-ignore>
                  {humanReply
                    ? <p className="cv2-plain">{view.visibleContent}</p>
                    : <MarkdownMessage content={view.visibleContent} />}
                  {item.isStreaming && <span className="cv2-cursor" aria-hidden="true" />}
                </div>
              ) : null}

              {view.bodyBlocks.map((block, index) => {
                if (block.kind !== 'team_progress') return null;
                const statusText = typeof block.data?.statusText === 'string' ? block.data.statusText : '';
                if (!statusText) return null;
                return (
                  <div className="cv2-status" role="status" aria-label={statusText} key={`body:${index}`}>
                    <span className="cv2-status__dot" aria-hidden="true" />
                    <span>{statusText}</span>
                  </div>
                );
              })}

              {view.attachments.length > 0 && <ChatV2Attachments attachments={view.attachments} sessionId={chat.currentSession?.id} tenantId={chat.tenantId} />}

              {view.belowBlocks.map((block, index) => {
                if (block.kind === 'harness_artifacts') {
                  const artifacts = Array.isArray(block.data?.artifacts)
                    ? block.data.artifacts as HarnessWorkspaceArtifact[]
                    : [];
                  return (
                    <ChatV2Artifacts
                      key={`below:artifacts:${index}`}
                      artifacts={artifacts}
                      tenantId={chat.tenantId}
                      sessionId={chat.activeConversationId || ''}
                    />
                  );
                }
                if (block.kind === 'knowledge_citations') {
                  const citations = Array.isArray(block.data?.citations)
                    ? block.data.citations as KnowledgeCitation[]
                    : [];
                  return (
                    <ChatV2Citations
                      key={`below:citations:${index}`}
                      citations={citations}
                      onOpen={chat.setActiveCitation}
                    />
                  );
                }
                return null;
              })}

              <ChatV2TailRows chat={chat} view={view} />
            </>
          )}

          {showFoot && (
            <footer className="cv2-foot">
              <div className="cv2-foot__acts">
                <button
                  type="button"
                  className={`cv2-icon-btn${item.feedback_rating === 'up' ? ' is-on' : ''}`}
                  aria-label="点赞"
                  title="有帮助"
                  onClick={() => void chat.rateMessage(item, 'up')}
                >
                  <StaffdeckIcon name="thumb-up" size={13} />
                </button>
                <button
                  type="button"
                  className={`cv2-icon-btn${item.feedback_rating === 'down' ? ' is-on' : ''}`}
                  aria-label="点踩"
                  title="没帮助"
                  onClick={() => void chat.rateMessage(item, 'down')}
                >
                  <StaffdeckIcon name="thumb-down" size={13} />
                </button>
              </div>
            </footer>
          )}
        </div>
      </div>
    </div>
  );
}

/* --------------------------------------------------------------------------
   尾部块（场景 / 表单 / 草案 / 动作 / 转人工）
   -------------------------------------------------------------------------- */

type TailRow =
  | { type: 'scene'; blocks: SceneUiBlock[] }
  | { type: 'builtin'; block: A2UIBlock };

/**
 * 尾部分组，口径与 `tailSegments()` 一致，但**先摘出 v2 自己接管的 kind**
 * （无 module_key 的 text / handoff / form）。
 *
 * 为什么不能直接用 `tailSegments()`：它把 `handoff` / `text` 归成「场景块」，
 * 交给 `SceneBlockList` 就只能是纯文本；而 v2 的转人工卡要带目标人、已收集
 * 信息与「去待回答处理」入口，必须由本目录渲染。
 */
function buildTailRows(view: ChatV2MessageView): TailRow[] {
  const rows: TailRow[] = [];
  let sceneRun: SceneUiBlock[] = [];
  const flush = () => {
    if (sceneRun.length > 0) {
      rows.push({ type: 'scene', blocks: sceneRun });
      sceneRun = [];
    }
  };
  for (const block of view.tailBlocks) {
    const v2Handled = !block.module_key
      && ['text', 'handoff', 'form', 'slot_form', 'scheduled_task_draft', 'suggested_actions']
        .includes(block.kind);
    if (!v2Handled && isSceneBlock(block)) {
      sceneRun.push(toSceneBlock(block));
      continue;
    }
    flush();
    rows.push({ type: 'builtin', block });
  }
  flush();
  return rows;
}

function ChatV2TailRows({ chat, view }: { chat: UseChatSession; view: ChatV2MessageView }) {
  const { item } = view;
  const rows = buildTailRows(view);

  return (
    <>
      {rows.map((row, rowIndex) => {
        if (row.type === 'scene') {
          return (
            <SceneBlockList
              key={`tail:scene:${rowIndex}`}
              blocks={row.blocks}
              uiVariant="v2"
              onSendText={(text) => chat.sendQuickText(text)}
              onSubmitSlots={(values) => {
                const form = sceneFormForSubmit(row.blocks, values);
                if (!form) return;
                // scene id 必须一路带下去：提交文本没有触发关键词，不带就落回普通问答。
                void chat.submitSlotForm(form, values, sceneIdOf(item));
              }}
              onOpenExternal={(url) => {
                if (typeof window !== 'undefined') window.open(url, '_blank', 'noopener');
              }}
              renderForm={(data) => {
                const form = parseA2UIForm(normalizeFormData(data));
                if (!form) return null;
                return (
                  <div className="cv2-form">
                    <SlotFormCard
                      form={form}
                      onSubmit={(values) => void chat.submitSlotForm(form, values, sceneIdOf(item))}
                    />
                  </div>
                );
              }}
            />
          );
        }

        const block = row.block;
        if (block.kind === 'slot_form' || block.kind === 'form') {
          const form = parseA2UIForm(normalizeFormData(block.data));
          if (!form) return null;
          return (
            <div className="cv2-form" key={`tail:form:${rowIndex}`}>
              <SlotFormCard
                form={form}
                onSubmit={(values) => void chat.submitSlotForm(form, values, sceneIdOf(item))}
              />
            </div>
          );
        }
        if (block.kind === 'scheduled_task_draft') {
          const draft = block.data?.draft as ScheduledTaskDraftRead | undefined;
          if (!draft) return null;
          return (
            <div className="cv2-draft" key={`tail:draft:${rowIndex}`}>
              <ScheduledDraftCard
                draft={draft}
                createdTask={view.createdTask}
                onConfirm={(nextDraft) => void chat.confirmScheduledTask(nextDraft, item.id)}
                onDismiss={() => chat.dismissScheduledTaskDraft(item.id)}
              />
            </div>
          );
        }
        if (block.kind === 'suggested_actions') {
          const actions = Array.isArray(block.data?.actions)
            ? block.data.actions as Array<{ type?: string; label: string; text: string }>
            : [];
          if (actions.length === 0) return null;
          const handoffActions = actions.filter((action) => action.type === 'handoff');
          const normalActions = actions.filter((action) => action.type !== 'handoff');
          return (
            <Fragment key={`tail:actions:${rowIndex}`}>
              {handoffActions.map((action) => (
                <ChatV2HandoffAction
                  key={`handoff:${action.text}`}
                  action={action}
                  chat={chat}
                />
              ))}
              {normalActions.length > 0 && (
                <div className="cv2-actions">
                  {normalActions.map((action) => (
                    <button
                      key={`${action.type || 'action'}:${action.text}`}
                      type="button"
                      className="cv2-action"
                      onClick={() => chat.sendQuickText(action.text)}
                    >
                      <StaffdeckIcon name="spark" size={12} />
                      {action.label}
                    </button>
                  ))}
                </div>
              )}
            </Fragment>
          );
        }
        if (block.kind === 'handoff') {
          return <ChatV2HandoffCard key={`tail:handoff:${rowIndex}`} block={block} chat={chat} />;
        }
        if (block.kind === 'text') {
          return <ChatV2SceneText key={`tail:text:${rowIndex}`} block={block} chat={chat} />;
        }
        // 未知 / 没有渲染器的 kind：明确标注，不静默丢弃。
        return <ChatV2UnsupportedBlock key={`tail:unknown:${rowIndex}`} block={block} />;
      })}
    </>
  );
}

/* --------------------------------------------------------------------------
   错误卡
   -------------------------------------------------------------------------- */

function errorCodeOf(item: ChatMessage): string {
  const direct = item.metadata?.error_code;
  if (typeof direct === 'string' && direct.trim()) return direct.trim();
  const nested = item.metadata?.error;
  if (nested && typeof nested === 'object' && !Array.isArray(nested)) {
    const code = (nested as Record<string, unknown>).code;
    if (typeof code === 'string' && code.trim()) return code.trim();
  }
  return '';
}

/**
 * v2 错误卡（设计稿 `.error-card`）。
 *
 * 「重试」不是新的请求能力：它把**上一条用户提问**重新交给 `chat.sendQuickText`，
 * 走正常发送链路（排队、模型校验、停止能力都沿用 hook 的既有逻辑）。
 */
function ChatV2ErrorCard({
  message,
  item,
  retryText,
  onRetry,
}: {
  message: string;
  item: ChatMessage;
  retryText: string;
  onRetry: () => void;
}) {
  const code = errorCodeOf(item);
  return (
    <div className="cv2-error">
      <div className="cv2-error__head">
        <StaffdeckIcon name="warning" size={14} />
        本次执行未完成
      </div>
      {message && <p className="cv2-error__text">{message}</p>}
      <div className="cv2-error__foot">
        {code && <code className="cv2-error__code">{code}</code>}
        <span className="cv2-error__spacer" />
        {retryText ? (
          <button type="button" className="cv2-btn cv2-btn--danger" onClick={onRetry}>
            <StaffdeckIcon name="refresh" size={12} />
            重试本轮
          </button>
        ) : null}
      </div>
    </div>
  );
}