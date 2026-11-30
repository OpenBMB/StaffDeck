import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
} from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import {
  ApiError,
  SHOW_DEBUG,
  TENANT_ID,
  api,
  fetchChatAttachmentParseJob,
  isAuthError,
  streamChatTurn,
  uploadChatAttachments,
  type ChatAttachmentParseJob,
  type StreamEvent,
} from '@/api/client';
import { clearEnterpriseAuthSession, getEnterpriseAuthSession } from '@/auth';
import {
  emitAgentScopeChange,
  isTeamScope,
  persistSharedAgentScope,
} from '@/lib/agent-scope-storage';
import {
  getDispatcher,
  listDispatchers,
  dispatchFallbackShortLabel,
  type DispatcherRead,
} from '@/lib/dispatcher';
import { getClientTimeZone } from '@/lib/timezone';
import {
  handoffNotificationSupport,
  notifyNewHandoffs,
  requestHandoffNotificationPermission,
} from '@/lib/handoffNotifications';
import type { HandoffNotificationSupport } from '@/lib/handoffNotifications';
import {
  agentResourceCount,
  employeeDisplayName,
  employeeProfile,
  visibleChatEmployees,
} from '@/employee';
import { notify } from '@/components/ui/app-toast';
import { freeModelNotice, knowledgeCitationsHidden } from './chatHelpers';
import { useI18n } from '@/i18n';
import type {
  AgentProfileRead,
  ChatAttachmentRead,
  ChatSlashCommand,
  ChatMessage,
  ChatSession,
  ChatSessionEventRead,
  ChatTurnResponse,
  HumanHandoffRead,
  KnowledgeCitation,
  ModelConfigRead,
  ScheduledTaskDraftRead,
  ScheduledTaskRead,
  TurnTraceRead,
  UIConfigRead,
} from '@/types';

import {
  CHAT_STREAM_IDLE_TIMEOUT_MS,
  CHAT_STREAM_IDLE_CHECK_INTERVAL_MS,
  CHAT_STREAM_HEARTBEAT_GRACE_MS,
  CHAT_ZOMBIE_TURN_SILENCE_MS,
  GENERAL_SKILL_STATE_PHASES,
  HANDOFF_PROJECTION_EVENTS,
  HIDDEN_GENERAL_SKILL_TRACE_PHASES,
  RUNNING_EVENT_RECOVERY_WINDOW_MS,
  SELECTED_AGENT_STORAGE_KEY,
  STREAM_TERMINAL_EVENTS,
  attachTurnIdsToServerMessages,
  buildTurnAliasMap,
  canonicalMessageTurnId,
  canonicalTurnIdForValue,
  clipboardContainsComposerImage,
  computeMergedMessages,
  draftConversationKey,
  effectiveMessageTurnId,
  eventTraceTurnId,
  explicitStreamTurnId,
  extractPastedComposerFiles,
  generalSkillTraceDetail,
  generalSkillTraceOutput,
  harnessEventTraceLine,
  hasAssistantCarrierForTurn,
  hasAssistantMessageForTurn,
  hasRenderableStreamingText,
  formatTracePayload,
  hasRecoverableEventProgress,
  hasServerMessageForTurn,
  isDraftConversationKey,
  isKnowledgeTracePhase,
  isMissingChatSessionError,
  isRecoverableRunningTrace,
  isScheduledSession,
  isStreamingMessageId,
  isTerminalSessionEvent,
  knowledgeResultTraceDetail,
  knowledgeTraceDetail,
  knowledgeTraceLineId,
  knowledgeTraceText,
  latestUserMessageForTurn,
  loadSessionReadTimes,
  mergeTraceLine,
  mergeTurnTraceSnapshot,
  modelStorageKey,
  normalizeMessageText,
  normalizeSessionEventForStream,
  normalizeTraceSkill,
  normalizeTraceTool,
  parseMessageTime,
  persistSessionReadTimes,
  publicStreamPhase,
  reflectionTraceDetail,
  routerDecisionTraceLine,
  sameRoleTurn,
  scheduledDraftForMessage,
  sessionFilterStorageKey,
  shouldDeferPersistedEventToLiveStream,
  shouldKeepRealtimeMessage,
  slotSubmissionText,
  stepResultTraceLine,
  streamErrorTraceLine,
  streamSkillLabel,
  streamingMessageId,
  timestampAfterMessage,
  toolTraceDetail,
  toRequestAttachment,
  upsertStreamingTracePlaceholder,
  upsertTraceStatusPlaceholder,
} from './chatHelpers';
import {
  createEmptySlot,
  createStreamSlot,
  createTurnTrace,
  type A2UIForm,
  type ComposerAttachment,
  type ComposerInteractionMode,
  type SessionSlot,
  type StreamSlot,
  type TraceLine,
  type TurnTrace,
} from './chatTypes';
import {
  pendingComposerAttachment,
  readyAttachmentsOf,
  uploadAttachment,
} from './attachmentUpload';
import {
  chatQueueStorageKey,
  readQueuedChatTurns,
  writeQueuedChatTurns,
  type PreparedChatTurn,
} from './chatQueueStorage';
import { buildSessionFilterOptions } from './sessionFilterOptions';

const CHAT_BASE_PATH = '/workspace/chat';
const STREAM_TEXT_EVENTS = new Set(['stream_replace', 'stream_delta', 'token']);
const STREAM_RELAY_RECOVERY_POLL_INTERVAL_MS = 5 * 1000;
// 空闲（无运行中轮次）时降低轮询频率：历史 2.5s 常驻轮询在空闲聊天页约 3 req/s。
const SESSIONS_ACTIVE_POLL_INTERVAL_MS = 2500;
const SESSIONS_IDLE_POLL_INTERVAL_MS = 15000;
const SESSION_EVENTS_IDLE_POLL_INTERVAL_MS = 30000;
// 「待回答」轮询：页面可见时 15s，切到后台降到 60s。
//
// 后台必须继续轮询，否则桌面通知永远不会触发——而「切走了没人看红标」正是
// 最需要提醒的时刻。降频是为了别让后台标签页常驻一个 15s 的请求。
const HANDOFF_POLL_INTERVAL_MS = 15000;
const HANDOFF_POLL_INTERVAL_HIDDEN_MS = 60000;
// 突发请求合并窗口：发送一条消息会在同一秒内触发多个刷新源（流结束处理、
// terminal turn 同步、轮询 effect 重建），对同一会话的 messages/trace/sessions
// 重复请求。窗口内的重复调用复用同一个在途 Promise；窗口必须明显小于最小
// 轮询间隔（terminal sync 退避 900ms、running 轮询 1.5s），否则会吞掉新鲜数据。
const CHAT_FETCH_COALESCE_MS = 600;
const DEFAULT_SCHEDULE_TIME = '09:00';
const SCHEDULE_WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'] as const;
// Shared with the management shell (App.tsx `ENTERPRISE_SIDEBAR_STORAGE_KEY`) so
// the collapse state is preserved when switching between 管理端 and 对话端.
// Stored as '1' (expanded) / '0' (collapsed); unset defaults to expanded.
const ENTERPRISE_SIDEBAR_STORAGE_KEY = 'ultrarag_enterprise_sidebar_expanded';
const MISSING_MODEL_CONFIG_PATTERN = /missing_model_config|missing model config|没有默认模型配置|没有可用模型|模型配置不存在|模型未配置/i;
const MODEL_CONFIGS_UPDATED_EVENT = 'ultrarag-enterprise-model-configs-updated';

function isMissingModelConfigurationError(value: unknown): boolean {
  if (value instanceof ApiError) {
    return MISSING_MODEL_CONFIG_PATTERN.test(`${value.message}\n${value.body}`);
  }
  if (typeof value === 'string') {
    return MISSING_MODEL_CONFIG_PATTERN.test(value);
  }
  if (!value || typeof value !== 'object') return false;
  try {
    return MISSING_MODEL_CONFIG_PATTERN.test(JSON.stringify(value));
  } catch {
    return false;
  }
}

function chatSessionPath(id: string): string {
  return `${CHAT_BASE_PATH}/${id}`;
}

function queuedTurnPreview(turn: PreparedChatTurn): ChatMessage {
  return {
    id: `queued_${turn.turnId}`,
    turnId: turn.turnId,
    role: 'user',
    content: turn.text,
    metadata: {
      queued: true,
      ...(turn.attachments.length ? { attachments: turn.attachments } : {}),
      ...(turn.interactionMode === 'scheduled_task' ? { interaction_mode: 'scheduled_task' } : {}),
    },
    created_at: turn.createdAt,
  };
}

type DraftScheduleType = 'once' | 'daily' | 'weekly' | 'monthly';
type DraftScheduleFormatter = (schedule: Record<string, unknown>) => string;

const DRAFT_SCHEDULE_FORMATTERS: Record<DraftScheduleType, DraftScheduleFormatter> = {
  once: (schedule) => `一次性 ${typeof schedule.run_at === 'string' ? schedule.run_at : '待确认时间'}`,
  weekly: (schedule) => `每周 ${formatScheduleWeekdays(schedule.weekdays)} ${scheduleTime(schedule)}`,
  monthly: (schedule) => `每月 ${schedule.day_of_month || 1} 号 ${scheduleTime(schedule)}`,
  daily: (schedule) => `每天 ${scheduleTime(schedule)}`,
};

function scheduleTime(schedule: Record<string, unknown>): string {
  return typeof schedule.time === 'string' ? schedule.time : DEFAULT_SCHEDULE_TIME;
}

function normalizeDraftScheduleType(value: unknown): DraftScheduleType {
  if (typeof value !== 'string') return 'daily';
  return value in DRAFT_SCHEDULE_FORMATTERS ? (value as DraftScheduleType) : 'daily';
}

function formatScheduleWeekdays(value: unknown): string {
  if (!Array.isArray(value)) return SCHEDULE_WEEKDAY_LABELS[0];
  const labels = value
    .map((item) => Number(item))
    .filter((item) => Number.isInteger(item) && item >= 0 && item < SCHEDULE_WEEKDAY_LABELS.length)
    .map((item) => SCHEDULE_WEEKDAY_LABELS[item]);
  return labels.length ? labels.join('、') : SCHEDULE_WEEKDAY_LABELS[0];
}

function formatScheduledTaskDraftSchedule(draft?: Partial<ScheduledTaskDraftRead> | Record<string, unknown>): string {
  const schedule = draft?.schedule && typeof draft.schedule === 'object' && !Array.isArray(draft.schedule)
    ? draft.schedule as Record<string, unknown>
    : {};
  const scheduleType = normalizeDraftScheduleType(draft?.schedule_type);
  return DRAFT_SCHEDULE_FORMATTERS[scheduleType](schedule);
}

function scheduledTaskDraftTraceDetail(draft?: Partial<ScheduledTaskDraftRead> | Record<string, unknown>): string | undefined {
  const title = typeof draft?.title === 'string' ? draft.title.trim() : '';
  return [title, formatScheduledTaskDraftSchedule(draft), '等待确认后启用'].filter(Boolean).join(' · ');
}

function scheduledTaskTraceLines(draft?: Partial<ScheduledTaskDraftRead> | Record<string, unknown>): TraceLine[] {
  return [
    {
      id: 'scheduled_task_intent',
      kind: 'decision',
      text: '识别定时任务需求',
      detail: '用户选择了创建定时任务模式',
      state: 'completed',
      icon: 'judge',
    },
    {
      id: 'scheduled_task_parse',
      kind: 'decision',
      text: '解析执行计划',
      detail: `计划：${formatScheduledTaskDraftSchedule(draft)}`,
      state: 'completed',
      icon: 'advance',
    },
    {
      id: 'scheduled_task_draft',
      kind: 'decision',
      text: '生成定时任务草案',
      detail: scheduledTaskDraftTraceDetail(draft),
      state: 'completed',
      icon: 'advance',
    },
  ];
}

function scheduledTaskStatusTraceLine(phase: string, data: Record<string, unknown>): TraceLine | null {
  if (phase === 'scheduled_task_intent') {
    return {
      id: 'scheduled_task_intent',
      kind: 'decision',
      text: '识别定时任务需求',
      detail: '用户选择了创建定时任务模式',
      state: 'running',
      icon: 'judge',
    };
  }
  if (phase === 'scheduled_task_parse') {
    return {
      id: 'scheduled_task_parse',
      kind: 'decision',
      text: '解析执行计划',
      state: 'running',
      icon: 'advance',
    };
  }
  if (phase === 'scheduled_task_draft') {
    return {
      id: 'scheduled_task_draft',
      kind: 'decision',
      text: '生成定时任务草案',
      detail: scheduledTaskDraftTraceDetail(data),
      state: 'completed',
      icon: 'advance',
    };
  }
  return null;
}

export type UseChatSession = ReturnType<typeof useChatSession>;

export type UseChatSessionOptions = {
  /**
   * Anonymous mode for the public site embed: never redirect to login on a
   * missing/expired session (auth-only data simply stays empty). Without this
   * the hook bounces unauthenticated visitors off the page via
   * `window.location.href = '/'`.
   */
  anonymous?: boolean;
  /** Use a concrete session outside the workspace chat route (embedded / share). */
  sessionId?: string;
  /** Keep navigation and shared employee scope owned by the embedding page. */
  embedded?: boolean;
  /**
   * 分享链接访客模式：不加载站内模型列表（访客没有该接口权限），也不做模型校验。
   * 模型在创建分享时锁定，由后端在对话链路里强制覆盖。
   */
  shareMode?: boolean;
};

/**
 * 租户界面配置变更的跨标签页信号键。
 *
 * 配置页（超级管理员 → 界面配置）保存后写一条，对话页监听 `storage` 事件后重取。
 * 抽成常量而不是两端各写一份字面量：拼错一个字母会让「改完不生效」变成幽灵 bug，
 * 而且两边都不会报错。
 */
export const UI_CONFIG_UPDATED_STORAGE_KEY = 'staffdeck.ui_config.updated';

export function useChatSession(options: UseChatSessionOptions = {}) {
  const { anonymous = false, embedded = false, shareMode = false } = options;
  const { t } = useI18n();
  const { sessionId: routeSessionId, draftAgentId } = useParams<{ sessionId?: string; draftAgentId?: string }>();
  const sessionId = options.sessionId || routeSessionId;
  const navigate = useNavigate();
  const [auth] = useState(() => getEnterpriseAuthSession());
  const tenantId = auth?.user.tenant_id || TENANT_ID;
  const userId = auth?.user.id || '';
  const queueStorageKey = chatQueueStorageKey(tenantId, userId);
  const [restoredQueuedTurns] = useState(() => (
    readQueuedChatTurns(window.sessionStorage, queueStorageKey)
  ));
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionReadTimes, setSessionReadTimes] = useState<Record<string, string>>(() => loadSessionReadTimes(userId));
  const [agents, setAgents] = useState<AgentProfileRead[]>([]);
  const [agentsLoaded, setAgentsLoaded] = useState(false);
  /**
   * 员工小队清单。`/api/chat/agents` 是员工口径（后端不一定回 dispatcher），
   * 小队要单独从 `/api/enterprise/dispatchers` 拿，切换器才有「小队」这一段。
   */
  const [dispatchers, setDispatchers] = useState<DispatcherRead[]>([]);
  /**
   * 多智能体（kind=dispatcher）的详情：/api/chat/agents 只回普通员工口径的
   * AgentProfileRead，**不含 members / config**，而对话端空状态要展示「成员有谁」
   * 与「无法匹配时怎么办」，所以按需单独拉一次详情。
   */
  const [displayedDispatcher, setDisplayedDispatcher] = useState<DispatcherRead | null>(null);
  /** 详情请求是否已结束（成功或失败都算）：空状态据此区分「加载中」与「真的没成员」。 */
  const [displayedDispatcherLoaded, setDisplayedDispatcherLoaded] = useState(false);
  const [selectedAgentId, setSelectedAgentId] = useState(() => window.localStorage.getItem(SELECTED_AGENT_STORAGE_KEY) || '');
  const [sessionAgentFilter, setSessionAgentFilter] = useState(() => (
    window.localStorage.getItem(sessionFilterStorageKey(userId))
    || window.localStorage.getItem(SELECTED_AGENT_STORAGE_KEY)
    || 'all'
  ));
  const [modelConfigs, setModelConfigs] = useState<ModelConfigRead[]>([]);
  const [selectedModelConfigId, setSelectedModelConfigId] = useState(
    () => window.localStorage.getItem(modelStorageKey(tenantId)) || '',
  );
  const [modelConfigsLoading, setModelConfigsLoading] = useState(Boolean(auth) && !shareMode);
  const [modelConfigsLoadError, setModelConfigsLoadError] = useState('');
  const [modelSetupOpen, setModelSetupOpen] = useState(false);
  const [input, setInput] = useState('');
  // 输入框内容的 ref 镜像：loadSessions 只用它做「自动打开新定时任务会话」的哨兵判断。
  // 绝不能把 input 放进 loadSessions 的 deps —— 那会让 loadSessions 每次击键都换 identity，
  // 连锁触发所有依赖它的 effect（曾导致每击键 4 个请求的洪水）。
  const composerInputRef = useRef('');
  useEffect(() => {
    composerInputRef.current = input;
  }, [input]);
  const [slashCommands, setSlashCommands] = useState<ChatSlashCommand[]>([]);
  const [composerAttachments, setComposerAttachments] = useState<ComposerAttachment[]>([]);
  const [composerDragActive, setComposerDragActive] = useState(false);
  const [composerPlusOpen, setComposerPlusOpen] = useState(false);
  const [composerIntent, setComposerIntent] = useState<Exclude<ComposerInteractionMode, 'normal'> | null>(null);
  // 「互联网检索」开关（输入框左上角胶囊）。默认关闭：关闭时请求体不带
  // web_search 字段，后端 web_search 能力根本不进入冻结清单。开关是
  // **每轮对话的选择**，随 prepared turn 进队列，重连恢复后仍然生效。
  const [webSearchEnabled, setWebSearchEnabled] = useState(false);
  const [lastTurn, setLastTurn] = useState<ChatTurnResponse | null>(null);
  const [renameSession, setRenameSession] = useState<ChatSession | null>(null);
  const [renameTitle, setRenameTitle] = useState('');
  const [savingRename, setSavingRename] = useState(false);
  const [pendingDelete, setPendingDelete] = useState<ChatSession | null>(null);
  const [deletingSession, setDeletingSession] = useState(false);
  const [storeTick, setStoreTick] = useState(0);
  const [streamTick, setStreamTick] = useState(0);
  const [traceTick, setTraceTick] = useState(0);
  const [feedbackTick, setFeedbackTick] = useState(0);
  const [queuedTurnsTick, setQueuedTurnsTick] = useState(0);
  const [expandedTraceIds, setExpandedTraceIds] = useState<string[]>([]);
  const [collapsedTraceIds, setCollapsedTraceIds] = useState<string[]>([]);
  const [scheduledDrafts, setScheduledDrafts] = useState<Record<string, ScheduledTaskDraftRead>>({});
  const [createdScheduledTasks, setCreatedScheduledTasks] = useState<Record<string, ScheduledTaskRead>>({});
  const [dismissedDraftMessageIds, setDismissedDraftMessageIds] = useState<string[]>([]);
  const persistChatSessionAgentFilter = useCallback((value: string) => {
    const next = value || 'all';
    setSessionAgentFilter(next);
    window.localStorage.setItem(sessionFilterStorageKey(userId), next);
  }, [userId]);
  const [activeCitation, setActiveCitation] = useState<KnowledgeCitation | null>(null);
  const [handoffs, setHandoffs] = useState<HumanHandoffRead[]>([]);
  const [handoffsLoading, setHandoffsLoading] = useState(false);
  const [showHandoffInbox, setShowHandoffInbox] = useState(false);
  const [handoffReplies, setHandoffReplies] = useState<Record<string, string>>({});
  // 待回答里按 handoff 分组的附件草稿（键是 handoff.id）：每个卡片各传各的，
  // 关掉弹窗再打开仍保留草稿，避免误关一次就把选好的图丢了。
  const [handoffAttachments, setHandoffAttachments] = useState<
    Record<string, ComposerAttachment[]>
  >({});
  const handoffUploadControllersRef = useRef(new Map<string, AbortController>());
  const [isComposing, setIsComposing] = useState(false);
  const [runningTurn, setRunningTurn] = useState<{ sessionId: string; turnId: string } | null>(null);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => (
    window.localStorage.getItem(ENTERPRISE_SIDEBAR_STORAGE_KEY) === '0'
  ));
  const [uiConfig, setUiConfig] = useState<UIConfigRead>({
    tenant_id: tenantId,
    show_thinking_trace: true,
    show_skill_trace: true,
    show_tool_trace: true,
    show_knowledge_citations: true,
    reflection_max_rounds: 1,
    agent_loop_max_actions: 32,
    context_token_budget: 32_000,
    context_compaction_trigger_ratio: 0.7,
    context_recent_round_limit: 6,
    context_long_summary_token_budget: 4_000,
    context_medium_summary_token_budget: 4_000,
    context_allowed_roles: ['user', 'assistant'],
    context_long_summary_prefix: '历史的信息可以被总结为：',
    context_medium_summary_prefix: '近期的历史信息总结为：',
    sandbox_enabled: false,
    harness_storage_path: '',
    effective_harness_storage_path: '',
    sandbox_network_mode: 'all',
    sandbox_allowed_domains: [],
    updated_at: '',
  });
  const chatMessagesRef = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const isChatProgrammaticScrollRef = useRef(false);
  const isChatStickyToBottomRef = useRef(true);
  const lastActiveConversationIdRef = useRef<string | null>(null);
  const lastDisplayedMessageCountRef = useRef(0);
  const terminalTurnSyncRef = useRef(new Map<string, { startedAt: number; timer: number | null }>());
  const storeRef = useRef(new Map<string, SessionSlot>());
  const streamRef = useRef(new Map<string, StreamSlot>());
  const turnTraceRef = useRef(new Map<string, TurnTrace>());
  /**
   * 按轮次记「这一轮由哪个成员答的」，供 `updateStreaming` 给**流式气泡**补
   * `metadata.dispatch`。
   *
   * 为什么必须单独存一份：服务端只把 dispatch 归属写进**最终答案消息**的
   * metadata，而流式期间的前端草稿气泡（`updateStreaming` 里那个
   * `draftStreamingMessage`）原本不带任何 metadata —— 于是「由 X 回答」chip
   * 只在刷新后才出现，流式那 30s 里页面和普通员工不一致（用户明确要求一致）。
   *
   * 写入时机只认 `dispatch_notice`（它在成员真正开跑**之后**才发）：不认提前的
   * `dispatch_decision`，否则成员跑挂/走了 clarify 兜底时，chip 会错误地挂上
   * 「由 X 回答」。
   */
  const turnDispatchRef = useRef(new Map<string, {
    member_agent_id?: string;
    member_name: string;
    intent?: string | null;
    confidence?: number | null;
  }>());
  const locallyCancelledSessionIdsRef = useRef(new Set<string>());
  const scheduledEventIdsRef = useRef(new Set<string>());
  // 已本地判定为僵尸并收尾的 turnId：避免事件恢复轮询反复将其重新标记为运行中。
  const zombieTurnIdsRef = useRef(new Set<string>());
  // 突发请求合并：key -> { promise, at }，见 CHAT_FETCH_COALESCE_MS 注释。
  const fetchCoalesceRef = useRef(new Map<string, { promise: Promise<unknown>; at: number }>());
  const scheduledEventPollsRef = useRef(new Map<string, Promise<void>>());
  const knownSessionIdsRef = useRef(new Set<string>());
  const optimisticSessionIdsRef = useRef(new Set<string>());
  const pendingPromotedSessionIdRef = useRef<string | null>(null);
  const queuedTurnsRef = useRef<PreparedChatTurn[]>(restoredQueuedTurns);
  const queuedTurnProcessingRef = useRef(false);
  const queuedTurnPreviewsRestoredRef = useRef(false);
  // 页面不可见时暂停空闲轮询，回前台立即补刷一次。
  const [documentVisible, setDocumentVisible] = useState(() => typeof document === 'undefined' || !document.hidden);
  const sessionsInitializedRef = useRef(false);
  const autoOpenedSessionIdsRef = useRef(new Set<string>());
  const loadErrorNoticeRef = useRef<Record<string, number>>({});
  const uploadControllersRef = useRef(new Map<string, AbortController>());

  const notifyStore = useCallback(() => setStoreTick((value) => value + 1), []);
  const notifyStream = useCallback(() => setStreamTick((value) => value + 1), []);
  const notifyTrace = useCallback(() => setTraceTick((value) => value + 1), []);
  const notifyFeedback = useCallback(() => setFeedbackTick((value) => value + 1), []);
  const notifyQueue = useCallback(() => setQueuedTurnsTick((value) => value + 1), []);
  const persistQueuedTurns = useCallback(() => (
    writeQueuedChatTurns(window.sessionStorage, queueStorageKey, queuedTurnsRef.current)
  ), [queueStorageKey]);

  const redirectToLogin = useCallback(() => {
    if (anonymous) return;
    clearEnterpriseAuthSession();
    window.location.href = '/';
  }, [anonymous]);

  useEffect(() => () => {
    uploadControllersRef.current.forEach((controller) => controller.abort());
    uploadControllersRef.current.clear();
  }, []);

  const updateChatStickiness = useCallback(() => {
    const element = chatMessagesRef.current;
    if (!element) return;
    const remainingScroll = element.scrollHeight - element.clientHeight - element.scrollTop;
    isChatStickyToBottomRef.current = remainingScroll <= 96;
  }, []);

  const finishProgrammaticChatScroll = useCallback(() => {
    window.requestAnimationFrame(() => {
      updateChatStickiness();
      isChatProgrammaticScrollRef.current = false;
    });
  }, [updateChatStickiness]);

  const handleChatMessagesScroll = useCallback(() => {
    if (isChatProgrammaticScrollRef.current) return;
    updateChatStickiness();
  }, [updateChatStickiness]);

  const notifyRequestError = useCallback((scope: string, error: unknown, fallback: string) => {
    if (isAuthError(error)) {
      redirectToLogin();
      return true;
    }
    const rawMessage = error instanceof Error ? error.message : fallback;
    const isNetworkError = error instanceof TypeError;
    const noticeKey = isNetworkError ? 'chat-network-error' : `chat-${scope}-error`;
    const now = Date.now();
    const lastShownAt = loadErrorNoticeRef.current[noticeKey] || 0;
    if (now - lastShownAt < 12000) return false;
    loadErrorNoticeRef.current[noticeKey] = now;
    notify.error(isNetworkError ? '接口连接失败，请检查本地服务或稍后重试' : (rawMessage || fallback), {
      id: noticeKey,
      duration: 3000,
    });
    return false;
  }, [redirectToLogin]);

  const scrollChatToBottom = useCallback((options?: { preserveShortContentTop?: boolean; force?: boolean }) => {
    const element = chatMessagesRef.current;
    if (!element) return;
    if (!options?.force && !isChatStickyToBottomRef.current) return;
    const targetScrollTop = Math.max(0, element.scrollHeight - element.clientHeight);
    const shortContentGuard = Math.min(520, element.clientHeight * 0.72);
    isChatProgrammaticScrollRef.current = true;
    if (options?.preserveShortContentTop && targetScrollTop <= shortContentGuard) {
      element.scrollTop = 0;
      finishProgrammaticChatScroll();
      return;
    }
    window.requestAnimationFrame(() => {
      element.scrollTop = Math.max(0, element.scrollHeight - element.clientHeight);
      window.requestAnimationFrame(() => {
        element.scrollTop = Math.max(0, element.scrollHeight - element.clientHeight);
        finishProgrammaticChatScroll();
      });
    });
  }, [finishProgrammaticChatScroll]);

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsed((current) => {
      const next = !current;
      window.localStorage.setItem(ENTERPRISE_SIDEBAR_STORAGE_KEY, next ? '0' : '1');
      return next;
    });
  }, []);

  const markSessionRead = useCallback((id: string, timestamp?: string) => {
    if (!id) return;
    const value = timestamp || new Date().toISOString();
    setSessionReadTimes((current) => {
      const currentTime = Date.parse(current[id] || '');
      const nextTime = Date.parse(value);
      if (Number.isFinite(currentTime) && Number.isFinite(nextTime) && currentTime >= nextTime) {
        return current;
      }
      const next = { ...current, [id]: value };
      persistSessionReadTimes(userId, next);
      return next;
    });
  }, [userId]);

  const currentSession = sessionId ? sessions.find((item) => item.id === sessionId) || null : null;
  /**
   * 小队也转成 AgentProfileRead 并进可选清单：
   * 切换器点小队会 navigate 到草稿页，`displayedAgent` 是从 availableAgents 里找的
   * —— 不并进来就会落到「没有这个员工」的空白草稿。
   */
  const dispatcherAgents = useMemo<AgentProfileRead[]>(
    () => dispatchers.map((row) => ({
      id: row.id,
      tenant_id: row.tenant_id,
      name: row.name,
      description: row.description || '',
      is_overall: false,
      status: row.status,
      kind: 'dispatcher',
      metadata: {
        ...(row.avatar_preset ? { avatar_preset: row.avatar_preset } : {}),
        dispatcher_members: row.members?.length ?? 0,
      },
      resources: [],
      created_at: row.created_at || '',
      updated_at: row.updated_at || '',
    })),
    [dispatchers],
  );
  const availableAgents = useMemo(() => {
    const base = shareMode ? agents : visibleChatEmployees(agents, auth?.user);
    if (dispatcherAgents.length === 0) return base;
    const known = new Set(base.map((item) => item.id));
    return [...base, ...dispatcherAgents.filter((item) => !known.has(item.id))];
  }, [agents, auth?.user, dispatcherAgents, shareMode]);
  const explicitDraftAgentId = draftAgentId || '';
  const routeDraftAgent = explicitDraftAgentId
    ? availableAgents.find((agent) => agent.id === explicitDraftAgentId) || null
    : null;
  const draftAgentLoading = Boolean(explicitDraftAgentId && !agentsLoaded);
  const invalidDraftAgentId = Boolean(explicitDraftAgentId && agentsLoaded && !routeDraftAgent);
  const defaultAgent = availableAgents.find((agent) => agent.id === selectedAgentId) || availableAgents[0] || null;
  // While a freshly created draft is being promoted to a real session, `navigate`
  // has not yet updated the `sessionId` route param. During that transition frame
  // we point the active conversation at the promoted (real) session id so we don't
  // resolve to the already-deleted draft slot and flash the empty state.
  const promotedSessionId = !sessionId ? pendingPromotedSessionIdRef.current : null;
  const activeDraftAgentId = invalidDraftAgentId || draftAgentLoading
    ? ''
    : explicitDraftAgentId || (!sessionId && !promotedSessionId ? (defaultAgent?.id || '') : '');
  const activeConversationId = sessionId || promotedSessionId || (activeDraftAgentId ? draftConversationKey(activeDraftAgentId) : '');
  const isDraftConversation = Boolean(activeDraftAgentId && !sessionId && !promotedSessionId);
  const draftAgent = activeDraftAgentId
    ? availableAgents.find((agent) => agent.id === activeDraftAgentId) || null
    : null;
  const sessionAgent = currentSession?.agent_id
    ? agents.find((agent) => agent.id === currentSession.agent_id) || null
    : null;
  const displayedAgent = invalidDraftAgentId || draftAgentLoading ? null : (sessionAgent || draftAgent || defaultAgent);
  const displayedProfile = displayedAgent ? employeeProfile(displayedAgent) : null;
  // 多智能体在花名册里也是 AgentProfileRead，只多了 kind —— 但 members/config
  // 只有 /api/enterprise/dispatchers/{id} 才回，所以这里单独补一次详情。
  const displayedAgentIsDispatcher = (displayedAgent?.kind || 'standard') === 'dispatcher';
  const displayedAgentId = displayedAgent?.id || '';

  /**
   * 这一轮消息实际归属的员工 id（入口胶囊取数、发送、表单提交共用同一个口径）。
   *
   * **不要在调用点再各写一遍 `a || b || c || d`**：胶囊按它取数、提交按它发
   * 消息，两处只要算得不一样，就会出现「胶囊露出来了、点了却发不出去」，
   * 或者「能发出去、胶囊却还是上一个员工的」。
   *
   * 注意取 `currentSession.agent_id` 而不是 `sessionAgent.id`：`sessionAgent`
   * 是「在花名册里查到的那个对象」，员工被移出花名册后它为 `null`，但会话
   * 上的 `agent_id` 依然有效 —— 用 `sessionAgent` 会让这类历史会话的胶囊
   * 整片消失。
   */
  const effectiveAgentId = currentSession?.agent_id
    || activeDraftAgentId
    || selectedAgentId
    || displayedAgent?.id
    || '';
  useEffect(() => {
    if (!displayedAgentIsDispatcher || !displayedAgentId) {
      setDisplayedDispatcher(null);
      setDisplayedDispatcherLoaded(false);
      return;
    }
    let cancelled = false;
    setDisplayedDispatcherLoaded(false);
    getDispatcher(displayedAgentId, tenantId)
      .then((row) => {
        if (!cancelled) setDisplayedDispatcher(row);
      })
      .catch(() => {
        // 读不到详情就退回「没有成员数据」的降级版式，不要在对话页弹错误
        if (!cancelled) setDisplayedDispatcher(null);
      })
      .finally(() => {
        if (!cancelled) setDisplayedDispatcherLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, [displayedAgentId, displayedAgentIsDispatcher, tenantId]);
  /*
   * 空态里的角色介绍 —— 直接用员工档案的「岗位描述」。
   *
   * 这句话挪到问候语正下方（`Hello 我是Jerry Hu 胡鹏飞！` 的下一行）之后，它
   * 的定位就变成「自报家门的第二句」，而不是一行标签。原来这里拼的是
   * `一名经验丰富的${roleName}`：roleName 只取到 metadata 里的岗位名（IT /
   * 行政 / 采购…），拼出来是「一名经验丰富的IT」，等于把岗位名又说了一遍，
   * 却没有告诉对方这位员工到底做什么、边界在哪。
   *
   * 真正承载这些信息的是 `agent.description`——员工档案编辑器里那个标着
   * 「岗位描述」的多行输入（`EmployeeProfileEditor.tsx` 的 `form.description`，
   * 占位文案「概括这个数字员工的岗位边界、服务风格和执行重点」）。员工在配置端
   * 认真写的就是它，空态没理由另拼一句。所以这里直接取它，为空则整段不渲染。
   *
   * 注意 `displayedProfile.roleName` 仍然保留：头像兜底文案、档案页等处还在用，
   * 只是不再拿来拼这句介绍。
   */
  const emptyRoleSummary = (displayedAgent?.description || '').trim();
  /*
   * `emptyStats`（资料 / 技能 / SOP 三个计数）随中间那张灰卡一起下线了：
   * 同一组数字在右侧 ChatContextRail 里已经常驻显示，空态再抄一遍属于重复；
   * 而且它是「我有什么」而不是「我是谁」，塞进自报家门的版式里反而打断阅读。
   */
  /*
   * 多智能体空状态：完全不套「#角色 / 资料 / 技能 / SOP」这套员工话术。
   * 它不配知识库/技能/工具，角色字段对它没有意义；用户在表单里真正填过的是
   * 「入口说明」（description）+「成员与路由规则」，所以这里就展示这两样。
   */
  const dispatcherMembers = displayedDispatcher?.members || [];
  const emptyDispatcherSummary = displayedAgentIsDispatcher
    ? (displayedDispatcher?.description || '').trim()
      // 说明没填时给一句能自解释的话，不要留空块
      || `我是 ${displayedAgent ? employeeDisplayName(displayedAgent) : '员工小队'}，先说需求，我来判断交给谁。`
    : '';
  const emptyDispatcherStats = displayedAgentIsDispatcher
    ? [
      { label: '同事', value: dispatcherMembers.length },
      { label: '无法匹配', value: dispatchFallbackShortLabel(displayedDispatcher?.config?.fallback_mode) },
      { label: '模型', value: displayedDispatcher?.model_name || '未配置' },
    ]
    : [];
  const sessionFilterOptions = useMemo(() => {
    return buildSessionFilterOptions(availableAgents, sessions, activeDraftAgentId);
  }, [activeDraftAgentId, availableAgents, sessions]);
  const visibleSidebarSessions = useMemo(() => {
    return sessionAgentFilter === 'all'
      ? sessions
      : sessions.filter((session) => session.agent_id === sessionAgentFilter);
  }, [sessionAgentFilter, sessions]);
  const enabledModelConfigs = useMemo(() => modelConfigs.filter((item) => item.enabled), [modelConfigs]);
  const selectedModelConfig = (
    enabledModelConfigs.find((item) => item.id === selectedModelConfigId)
    || enabledModelConfigs.find((item) => item.is_default)
    || enabledModelConfigs[0]
    || null
  );
  // 模型管理已开放给所有成员：每个人管理自己的模型。
  const canConfigureModels = Boolean(auth?.user) && !shareMode;
  // 当前员工开启了免费模式：没有自己的模型时后端自动走全局免费模型（每员工每天 10 问）。
  const displayedAgentFreeModel = displayedAgent?.free_model_enabled === true;
  // 分享访客的模型在分享创建时已锁定（后端在对话链路强制注入），不应出现“配置模型”提示。
  const showModelSetupNotice = !shareMode && !modelConfigsLoading && !modelConfigsLoadError && !selectedModelConfig && !displayedAgentFreeModel;
  const modelSetupNoticeText = t('当前账号还没有可用模型，发送消息前请先完成模型配置。');
  // 免费模式提示只对「自己没有可用模型」的用户出现：配了模型就走自己的，不必提醒。
  // 分享访客不提醒：模型由分享人的配置锁定，跟访客自己的模型/额度无关。
  const freeModelNoticeText = freeModelNotice({
    shareMode,
    freeModelEnabled: displayedAgentFreeModel,
    hasOwnModel: Boolean(selectedModelConfig),
    agentName: displayedAgent ? employeeDisplayName(displayedAgent) : undefined,
    remaining: displayedAgent?.free_model_remaining,
  });

  useEffect(() => {
    if (!auth || !displayedAgent?.id) {
      setSlashCommands([]);
      return;
    }
    let cancelled = false;
    api
      .get<ChatSlashCommand[]>(
        `/api/chat/slash-commands?tenant_id=${encodeURIComponent(tenantId)}&agent_id=${encodeURIComponent(displayedAgent.id)}`,
      )
      .then((rows) => {
        if (!cancelled) setSlashCommands(rows);
      })
      .catch(() => {
        if (!cancelled) setSlashCommands([]);
      });
    return () => {
      cancelled = true;
    };
  }, [auth, displayedAgent?.id, tenantId]);

  const changeModelConfig = useCallback((value: string) => {
    setSelectedModelConfigId(value);
    if (value) {
      window.localStorage.setItem(modelStorageKey(tenantId), value);
    } else {
      window.localStorage.removeItem(modelStorageKey(tenantId));
    }
  }, [tenantId]);

  const completeModelSetup = useCallback((model: ModelConfigRead) => {
    const next = [...modelConfigs.filter((item) => item.id !== model.id), model];
    setModelConfigs(next);
    window.dispatchEvent(new CustomEvent(MODEL_CONFIGS_UPDATED_EVENT, { detail: { models: next } }));
    setModelConfigsLoadError('');
    changeModelConfig(model.id);
  }, [changeModelConfig, modelConfigs]);

  const invalidateModelSelection = useCallback((modelId?: string) => {
    if (modelId) {
      setModelConfigs((current) => current.filter((item) => item.id !== modelId));
    } else {
      setModelConfigs([]);
    }
    changeModelConfig('');
    setModelSetupOpen(true);
  }, [changeModelConfig]);

  const ensureModelAvailable = useCallback(() => {
    // 分享访客不选模型：模型在创建分享时已锁定，由后端强制注入
    if (shareMode) return true;
    if (modelConfigsLoading) {
      notify.warning(t('模型配置正在加载，请稍后再发送'));
      return false;
    }
    if (modelConfigsLoadError) {
      notify.error(t('无法读取模型配置，请刷新页面后重试'));
      return false;
    }
    if (!selectedModelConfig) {
      // 免费员工：没有自己的模型也能发，后端自动解析全局免费模型并按「用户×员工×天」计 10 问配额
      if (displayedAgent?.free_model_enabled) return true;
      setModelSetupOpen(true);
      return false;
    }
    return true;
  }, [modelConfigsLoadError, modelConfigsLoading, selectedModelConfig, displayedAgent, shareMode, t]);

  const loadAgents = useCallback(async (preferredAgentId?: string) => {
    setAgentsLoaded(false);
    try {
      const rows = await api.get<AgentProfileRead[]>(`/api/chat/agents?tenant_id=${tenantId}`);
      setAgents(rows);
      setSelectedAgentId((current) => {
        // 历史残留的 team: 作用域不属于员工花名册；保持原值。
        if (isTeamScope(current)) return current;
        // 分享访客的花名册已由后端收敛到分享的那一个员工，前端不再做成员可见性过滤
        const employeeRows = shareMode ? rows : visibleChatEmployees(rows, auth?.user);
        if (preferredAgentId && employeeRows.some((item) => item.id === preferredAgentId)) return preferredAgentId;
        if (current && employeeRows.some((item) => item.id === current)) return current;
        const next = employeeRows[0]?.id || '';
        return next;
      });
    } catch {
      setAgents([]);
    } finally {
      setAgentsLoaded(true);
    }
  }, [auth?.user, shareMode, tenantId]);

  useEffect(() => {
    void loadAgents();
  }, [loadAgents]);

  // 小队清单：拉不到就静默降级（切换器少一段，不影响员工对话）
  const loadDispatchers = useCallback(async () => {
    try {
      setDispatchers(await listDispatchers(tenantId));
    } catch {
      setDispatchers([]);
    }
  }, [tenantId]);

  useEffect(() => {
    void loadDispatchers();
  }, [loadDispatchers]);

  // 免费员工对话完成后回填「今日剩余 X 问」：只刷新 free_model_remaining，不打扰花名册其余状态
  const refreshFreeQuota = useCallback(async () => {
    try {
      const rows = await api.get<AgentProfileRead[]>(`/api/chat/agents?tenant_id=${tenantId}`);
      setAgents((current) => {
        if (!current.some((row) => row.free_model_enabled)) return current;
        return current.map((row) => {
          if (!row.free_model_enabled) return row;
          const match = rows.find((item) => item.id === row.id);
          return match ? { ...row, free_model_remaining: match.free_model_remaining } : row;
        });
      });
    } catch {
      // 静默失败：剩余次数属附属展示信息
    }
  }, [tenantId]);

  useEffect(() => {
    const onAgentRefresh = () => {
      void loadAgents();
    };
    window.addEventListener('ultrarag-enterprise-agent-scope-refresh', onAgentRefresh);
    return () => window.removeEventListener('ultrarag-enterprise-agent-scope-refresh', onAgentRefresh);
  }, [loadAgents]);

  useEffect(() => {
    if (!invalidDraftAgentId) return;
    notify.error('Cannot access this agent', {
      id: `chat-invalid-draft-agent-${explicitDraftAgentId}`,
      duration: 3000,
    });
    navigate('/workspace/gallery', { replace: true });
  }, [explicitDraftAgentId, invalidDraftAgentId, navigate]);

  useEffect(() => {
    if (!activeDraftAgentId) return;
    setSelectedAgentId(activeDraftAgentId);
    if (draftAgentId) {
      persistChatSessionAgentFilter(activeDraftAgentId);
      persistSharedAgentScope(activeDraftAgentId, userId);
      emitAgentScopeChange(activeDraftAgentId);
    }
  }, [activeDraftAgentId, draftAgentId, persistChatSessionAgentFilter, userId]);

  useEffect(() => {
    const onScopeChange = (event: Event) => {
      const nextAgentId = (
        (event as CustomEvent<{ agentId?: string }>).detail?.agentId
        || window.localStorage.getItem(SELECTED_AGENT_STORAGE_KEY)
        || ''
      );
      if (!nextAgentId) return;
      setSelectedAgentId(nextAgentId);
      setSessionAgentFilter((current) => {
        if (current === 'all') return current;
        window.localStorage.setItem(sessionFilterStorageKey(userId), nextAgentId);
        return nextAgentId;
      });
    };
    window.addEventListener('ultrarag-enterprise-agent-scope-change', onScopeChange);
    return () => window.removeEventListener('ultrarag-enterprise-agent-scope-change', onScopeChange);
  }, [userId]);

  useEffect(() => {
    // 分享访客没有站内模型列表的访问权限；模型由分享锁定，后端在对话链路里强制注入
    if (!auth || shareMode) {
      setModelConfigsLoading(false);
      return;
    }
    setModelConfigsLoading(true);
    setModelConfigsLoadError('');
    api
      .get<ModelConfigRead[]>(`/api/enterprise/model-configs?tenant_id=${tenantId}`)
      .then((rows) => {
        setModelConfigs(rows);
        setSelectedModelConfigId((current) => {
          const enabledRows = rows.filter((item) => item.enabled);
          const stored = window.localStorage.getItem(modelStorageKey(tenantId)) || '';
          if (current && enabledRows.some((item) => item.id === current)) return current;
          if (stored && enabledRows.some((item) => item.id === stored)) return stored;
          const next = enabledRows.find((item) => item.is_default)?.id || enabledRows[0]?.id || '';
          if (next) {
            window.localStorage.setItem(modelStorageKey(tenantId), next);
          }
          return next;
        });
      })
      .catch((error) => {
        if (isAuthError(error)) {
          redirectToLogin();
          return;
        }
        setModelConfigsLoadError(error instanceof Error ? error.message : '模型配置加载失败');
      })
      .finally(() => setModelConfigsLoading(false));
  }, [auth, redirectToLogin, shareMode, tenantId]);

  useEffect(() => {
    const onModelConfigsUpdated = (event: Event) => {
      const rows = (event as CustomEvent<{ models?: ModelConfigRead[] }>).detail?.models;
      if (!rows) return;
      setModelConfigs(rows);
      setModelConfigsLoadError('');
      setModelConfigsLoading(false);
      setSelectedModelConfigId((current) => {
        const enabledRows = rows.filter((item) => item.enabled);
        if (current && enabledRows.some((item) => item.id === current)) return current;
        const next = enabledRows.find((item) => item.is_default)?.id || enabledRows[0]?.id || '';
        if (next) {
          window.localStorage.setItem(modelStorageKey(tenantId), next);
        } else {
          window.localStorage.removeItem(modelStorageKey(tenantId));
        }
        return next;
      });
    };
    window.addEventListener(MODEL_CONFIGS_UPDATED_EVENT, onModelConfigsUpdated);
    return () => window.removeEventListener(MODEL_CONFIGS_UPDATED_EVENT, onModelConfigsUpdated);
  }, [tenantId]);

  useEffect(() => {
    // 分享访客不弹：模型由分享人的配置锁定，访客没有可配置的模型
    if (shareMode) return;
    // 花名册未加载完时不判断：此时 displayedAgent 为空，免费标记读不到，会误弹对话框
    if (!auth || !agentsLoaded || modelConfigsLoading || modelConfigsLoadError || selectedModelConfig) return;
    // 免费员工不弹模型配置对话框：无模型也能对话（后端走全局免费模型）
    if (displayedAgent?.free_model_enabled) return;
    setModelSetupOpen(true);
  }, [auth, agentsLoaded, modelConfigsLoadError, modelConfigsLoading, selectedModelConfig, displayedAgent, shareMode]);

  const toggleTrace = useCallback((turnId: string, isExpanded = false) => {
    if (isExpanded) {
      setCollapsedTraceIds((current) => (current.includes(turnId) ? current : [...current, turnId]));
      setExpandedTraceIds((current) => current.filter((item) => item !== turnId));
      return;
    }
    setCollapsedTraceIds((current) => current.filter((item) => item !== turnId));
    setExpandedTraceIds((current) => (
      current.includes(turnId) ? current : [...current, turnId]
    ));
  }, []);

  const getSlot = useCallback((id: string): SessionSlot => {
    const store = storeRef.current;
    if (!store.has(id)) store.set(id, createEmptySlot());
    return store.get(id)!;
  }, []);

  const getStreamSlot = useCallback((id: string): StreamSlot => {
    const store = streamRef.current;
    if (!store.has(id)) store.set(id, createStreamSlot());
    return store.get(id)!;
  }, []);

  const getTurnTrace = useCallback((id: string): TurnTrace => {
    const store = turnTraceRef.current;
    if (!store.has(id)) store.set(id, createTurnTrace());
    return store.get(id)!;
  }, []);

  const forgetMissingSession = useCallback((id: string) => {
    knownSessionIdsRef.current.delete(id);
    optimisticSessionIdsRef.current.delete(id);
    if (queuedTurnsRef.current.some((item) => item.conversationId === id)) {
      queuedTurnsRef.current = queuedTurnsRef.current.filter((item) => item.conversationId !== id);
      persistQueuedTurns();
      notifyQueue();
    }
    storeRef.current.delete(id);
    streamRef.current.delete(id);
    locallyCancelledSessionIdsRef.current.delete(id);
    setSessions((current) => current.filter((item) => item.id !== id));
    setScheduledDrafts((current) => {
      if (!current[id]) return current;
      const next = { ...current };
      delete next[id];
      return next;
    });
    setCreatedScheduledTasks((current) => {
      const key = `session:${id}`;
      if (!current[key]) return current;
      const next = { ...current };
      delete next[key];
      return next;
    });
    notifyStore();
    notifyStream();
  }, [notifyQueue, notifyStore, notifyStream, persistQueuedTurns]);

  const upsertOptimisticSession = useCallback((session: ChatSession) => {
    optimisticSessionIdsRef.current.add(session.id);
    knownSessionIdsRef.current.add(session.id);
    setSessions((current) => {
      const existing = current.find((item) => item.id === session.id);
      const nextSession = existing
        ? { ...existing, ...session, updated_at: session.updated_at || existing.updated_at }
        : session;
      return [nextSession, ...current.filter((item) => item.id !== session.id)];
    });
  }, []);

  const applySessionTitleSummary = useCallback((targetSessionId: string, rawTitle: unknown) => {
    const title = typeof rawTitle === 'string' ? rawTitle.trim() : '';
    if (!targetSessionId || !title) return;
    setSessions((current) => current.map((item) => (item.id === targetSessionId ? { ...item, title } : item)));
  }, []);

  const upsertTraceLine = useCallback((turnId: string, line: TraceLine) => {
    const trace = getTurnTrace(turnId);
    const now = Date.now();
    const nextLine = trace.completedAt && line.state === 'running'
      ? { ...line, state: 'completed' as const }
      : line;
    const index = trace.lines.findIndex((item) => item.id === line.id);
    if (index >= 0) {
      const previous = trace.lines[index];
      const merged = mergeTraceLine(previous, nextLine);
      // 实时耗时：首次出现记起点；状态进入终态记终点（已有终点则保留）。
      const startedAt = previous.startedAt ?? now;
      const completedAt = merged.state !== 'running'
        ? previous.completedAt ?? now
        : previous.completedAt;
      const durationMs = merged.durationMs ?? previous.durationMs
        ?? (completedAt !== undefined ? Math.max(0, completedAt - startedAt) : undefined);
      trace.lines = [...trace.lines];
      trace.lines[index] = { ...merged, startedAt, completedAt, durationMs };
    } else {
      const startedAt = now;
      const completedAt = nextLine.state !== 'running' ? now : undefined;
      const durationMs = nextLine.durationMs
        ?? (completedAt !== undefined ? Math.max(0, completedAt - startedAt) : undefined);
      trace.lines = [...trace.lines, { ...nextLine, startedAt, completedAt, durationMs }].slice(-80);
    }
    notifyTrace();
  }, [getTurnTrace, notifyTrace]);

  const finishTrace = useCallback((turnId: string, failed = false) => {
    const trace = getTurnTrace(turnId);
    const now = Date.now();
    trace.completedAt = now;
    trace.durationMs = trace.durationMs ?? Math.max(0, now - trace.startedAt);
    trace.lines = trace.lines.map((line) => {
      if (line.state !== 'running') return line;
      const completedAt = line.completedAt ?? now;
      return {
        ...line,
        state: (failed ? 'failed' : 'completed') as TraceLine['state'],
        completedAt,
        durationMs: line.durationMs ?? Math.max(0, completedAt - (line.startedAt ?? now)),
      };
    });
    notifyTrace();
  }, [getTurnTrace, notifyTrace]);

  const pruneRealtime = useCallback((id: string) => {
    const slot = getSlot(id);
    const stream = getStreamSlot(id);
    const latestServerTime = Math.max(0, ...slot.serverMessages.map((item) => parseMessageTime(item.created_at)));
    slot.realtimeMessages = slot.realtimeMessages.filter((item) => {
      if (slot.serverMessages.some((serverMessage) => serverMessage.id === item.id)) return false;
      return shouldKeepRealtimeMessage(item, slot.serverMessages, latestServerTime, stream.turnId);
    });
  }, [getSlot, getStreamSlot]);

  const clearStreamSlot = useCallback((id: string, removeStreamingMessage = false) => {
    const stream = getStreamSlot(id);
    const clearingTurnId = stream.turnId || stream.cancelledTurnId || undefined;
    const streamChanged = Boolean(
      stream.timer
      || stream.loading
      || stream.phase
      || stream.accumulated
      || stream.turnId
      || stream.abortController
      || stream.relayRecoveryStartedAt
      || stream.relayRecoveryTurnId
    );
    if (stream.timer) {
      window.clearTimeout(stream.timer);
      stream.timer = null;
    }
    stream.loading = false;
    stream.phase = '';
    stream.accumulated = '';
    stream.turnId = null;
    stream.abortController = null;
    stream.relayRecoveryStartedAt = null;
    stream.relayRecoveryTurnId = null;
    if (removeStreamingMessage) {
      const slot = getSlot(id);
      const aliasMap = buildTurnAliasMap([...slot.serverMessages, ...slot.realtimeMessages]);
      const canonicalClearingTurnId = canonicalTurnIdForValue(clearingTurnId, aliasMap);
      const nextRealtime = slot.realtimeMessages.filter((item) => {
        if (!isStreamingMessageId(item.id, id)) return true;
        if (!clearingTurnId) return false;
        const itemTurnId = canonicalMessageTurnId(item, aliasMap);
        return itemTurnId !== canonicalClearingTurnId;
      });
      if (nextRealtime.length !== slot.realtimeMessages.length) {
        slot.realtimeMessages = nextRealtime;
        notifyStore();
      }
    }
    if (streamChanged) notifyStream();
  }, [getSlot, getStreamSlot, notifyStore, notifyStream]);

  const rekeyTurnTrace = useCallback((fromTurnId: string, toTurnId: string) => {
    if (!fromTurnId || !toTurnId || fromTurnId === toTurnId) return;
    const source = turnTraceRef.current.get(fromTurnId);
    if (!source) return;
    const target = turnTraceRef.current.get(toTurnId);
    if (!target) {
      turnTraceRef.current.set(toTurnId, source);
    } else {
      const nextLines = [...target.lines];
      source.lines.forEach((line) => {
        const index = nextLines.findIndex((item) => item.id === line.id);
        if (index >= 0) {
          nextLines[index] = mergeTraceLine(nextLines[index], line);
        } else {
          nextLines.push(line);
        }
      });
      target.lines = nextLines.slice(-80);
      target.startedAt = Math.min(target.startedAt, source.startedAt);
      target.completedAt = target.completedAt || source.completedAt;
    }
    turnTraceRef.current.delete(fromTurnId);
    // 轮次 id 被改写（服务端 session_created / user message id 回填）时，
    // 归属表跟着搬，否则改写后流式气泡取不到 dispatch、chip 会闪一下就没。
    const dispatchInfo = turnDispatchRef.current.get(fromTurnId);
    if (dispatchInfo && !turnDispatchRef.current.has(toTurnId)) {
      turnDispatchRef.current.set(toTurnId, dispatchInfo);
    }
    turnDispatchRef.current.delete(fromTurnId);
    setExpandedTraceIds((current) => {
      if (!current.includes(fromTurnId)) return current;
      const next = current.filter((item) => item !== fromTurnId);
      return next.includes(toTurnId) ? next : [...next, toTurnId];
    });
    setCollapsedTraceIds((current) => (
      current.includes(fromTurnId) ? current.map((item) => (item === fromTurnId ? toTurnId : item)) : current
    ));
    notifyTrace();
  }, [notifyTrace]);

  const bindRealtimeUserToServerMessage = useCallback((id: string, turnId: string, serverMessageId: string) => {
    if (!turnId || !serverMessageId) return;
    const slot = getSlot(id);
    const stream = getStreamSlot(id);
    let changed = false;
    slot.realtimeMessages = slot.realtimeMessages.map((item) => {
      if (item.turnId !== turnId) return item;
      changed = true;
      return {
        ...item,
        id: item.role === 'user' ? serverMessageId : item.id,
        serverMessageId: item.role === 'user' ? serverMessageId : item.serverMessageId,
        turnId: serverMessageId,
      };
    });
    slot.serverMessages = slot.serverMessages.map((item) => {
      if (item.id !== serverMessageId) return item;
      changed = true;
      return { ...item, turnId: serverMessageId };
    });
    if (stream.turnId === turnId) {
      stream.turnId = serverMessageId;
      changed = true;
    }
    if (stream.cancelledTurnId === turnId) {
      stream.cancelledTurnId = serverMessageId;
      changed = true;
    }
    setRunningTurn((current) => (
      current?.sessionId === id && current.turnId === turnId
        ? { sessionId: id, turnId: serverMessageId }
        : current
    ));
    rekeyTurnTrace(turnId, serverMessageId);
    if (changed) notifyStore();
  }, [getSlot, getStreamSlot, notifyStore, rekeyTurnTrace]);

  const displayedMessages = useMemo(() => {
    if (!activeConversationId) return [];
    void feedbackTick;
    void storeTick;
    void streamTick;
    void traceTick;
    void queuedTurnsTick;
    const merged = computeMergedMessages(
      getSlot(activeConversationId),
      getStreamSlot(activeConversationId).turnId,
    ).filter((item) => (
      item.metadata?.queued !== true
      && item.metadata?.message_visibility !== 'internal'
    ));
    // 注意：同轮「转接气泡 + 由 X 回答 chip」的去重**不在这里做**，
    // 而是在 MessageList 的 `dispatchInfoFor()` 里——那里才拿得到最终渲染顺序
    // 与完整的 alias 映射（本轮要先知道哪些轮次有转接气泡，才能决定是否挂 chip）。
    const queued = queuedTurnsRef.current
      .filter((turn) => turn.conversationId === activeConversationId)
      .map(queuedTurnPreview);
    return [...merged, ...queued];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeConversationId, feedbackTick, getSlot, getStreamSlot, queuedTurnsTick, storeTick, streamTick, traceTick]);

  const currentStream = useMemo(() => {
    void streamTick;
    return activeConversationId ? getStreamSlot(activeConversationId) : createStreamSlot();
  }, [activeConversationId, getStreamSlot, streamTick]);
  const currentTraceRunning = Boolean(
    currentStream.loading
    || (activeConversationId && runningTurn?.sessionId === activeConversationId),
  );
  const activeSessionReportsRunning = Boolean(
    activeConversationId
    && sessions.some((item) => (
      item.id === activeConversationId
      && (item.status === 'running' || item.status === 'executing')
    )),
  );
  const activeRunningTraceId = currentTraceRunning
    ? (currentStream.turnId || (runningTurn?.sessionId === activeConversationId ? runningTurn.turnId : '') || '')
    : '';
  const hasRunningDisplayedTrace = useMemo(() => {
    void traceTick;
    return displayedMessages.some((item) => {
      if (item.role !== 'assistant' || !item.isStreaming) return false;
      const trace = turnTraceRef.current.get(item.turnId || item.id);
      return Boolean(trace?.lines.some((line) => line.state === 'running'));
    });
  }, [displayedMessages, traceTick]);
  const currentSessionRunning = Boolean(
    currentStream.loading
    || (activeConversationId && runningTurn?.sessionId === activeConversationId)
    || hasRunningDisplayedTrace
    || activeSessionReportsRunning,
  );
  const readyComposerAttachments = useMemo(
    () => composerAttachments.filter((item) => item.uploadStatus === 'ready'),
    [composerAttachments],
  );
  const uploadingComposerAttachment = composerAttachments.some((item) => item.uploadStatus === 'uploading');
  const composerActive = Boolean(
    input.trim()
    || composerAttachments.length > 0
    || displayedMessages.length > 0
    || currentSessionRunning,
  );
  const showComposerAvatar = Boolean(activeConversationId && displayedProfile);
  const isCurrentStreamingTrace = useCallback((traceTurnId: string, item?: ChatMessage) => Boolean(
    currentTraceRunning
    && traceTurnId
    && (
      traceTurnId === activeRunningTraceId
      || traceTurnId === currentStream.turnId
      || (item?.role === 'assistant' && item.isStreaming)
    )
  ), [activeRunningTraceId, currentStream.turnId, currentTraceRunning]);

  useEffect(() => {
    if (!agentsLoaded || sessionsLoading || !sessionsInitializedRef.current) return;
    // 历史残留的 team 作用域不在员工过滤项里，但不能被重置掉。
    if (isTeamScope(sessionAgentFilter)) return;
    if (!sessionFilterOptions.some((item) => item.value === sessionAgentFilter)) {
      persistChatSessionAgentFilter('all');
    }
  }, [
    agentsLoaded,
    persistChatSessionAgentFilter,
    sessionAgentFilter,
    sessionFilterOptions,
    sessionsLoading,
  ]);
  const currentScheduledDraft = activeConversationId ? scheduledDrafts[activeConversationId] : undefined;
  const hasVisibleMessageScheduledDraft = displayedMessages.some((item) => (
    item.role === 'assistant'
    && !dismissedDraftMessageIds.includes(item.id)
    && Boolean(scheduledDraftForMessage(item))
  ));

  const loadSessions = useCallback(() => {
    const coalesceKey = 'sessions';
    const cached = fetchCoalesceRef.current.get(coalesceKey);
    if (cached && Date.now() - cached.at < CHAT_FETCH_COALESCE_MS) return cached.promise;
    const promise = api.get<ChatSession[]>(`/api/chat/sessions?tenant_id=${tenantId}`)
      .then(async (listedRows) => {
        let rows = listedRows;
        // 详情请求按需补发：仅当当前会话不在列表返回里时才单独拉取，
        // 避免空闲轮询每次固定多打一个 /sessions/{id} 请求。
        if (sessionId && !listedRows.some((row) => row.id === sessionId)) {
          const selectedRow = await api
            .get<ChatSession>(`/api/chat/sessions/${sessionId}?tenant_id=${tenantId}`)
            .catch(() => null);
          if (selectedRow) rows = [...listedRows, selectedRow];
        }
        const previousIds = new Set(knownSessionIdsRef.current);
        const initialized = sessionsInitializedRef.current;
        if (!initialized) {
          const initialReads = loadSessionReadTimes(userId);
          const nextReads = { ...initialReads };
          if (Object.keys(initialReads).length === 0) {
            rows.forEach((row) => {
              nextReads[row.id] = row.updated_at || new Date().toISOString();
            });
          }
          setSessionReadTimes(nextReads);
          persistSessionReadTimes(userId, nextReads);
          sessionsInitializedRef.current = true;
        }
        rows.forEach((row) => {
          knownSessionIdsRef.current.add(row.id);
          optimisticSessionIdsRef.current.delete(row.id);
        });
        const persistedIds = new Set(rows.map((row) => row.id));
        setSessions((current) => [
          ...current.filter((row) => optimisticSessionIdsRef.current.has(row.id) && !persistedIds.has(row.id)),
          ...rows,
        ]);
        if (!initialized) return;
        const newScheduledSession = rows.find((row) => (
          !previousIds.has(row.id)
          && isScheduledSession(row)
          && !autoOpenedSessionIdsRef.current.has(row.id)
        ));
        if (!newScheduledSession || embedded) return;
        autoOpenedSessionIdsRef.current.add(newScheduledSession.id);
        if (!composerInputRef.current.trim()) {
          getSlot(newScheduledSession.id);
          navigate(chatSessionPath(newScheduledSession.id));
        }
      })
      .catch((error) => {
        notifyRequestError('sessions', error, '会话加载失败');
      })
      .finally(() => {
        setSessionsLoading(false);
      });
    fetchCoalesceRef.current.set(coalesceKey, { promise, at: Date.now() });
    return promise;
  }, [embedded, getSlot, navigate, notifyRequestError, sessionId, tenantId, userId]);

  const handleMissingSession = useCallback((id: string) => {
    forgetMissingSession(id);
    loadSessions();
    // 分享访客没有站内路由可回退，留在 /share/<token> 由分享 surface 兜底展示。
    if (sessionId === id && !embedded && !shareMode) {
      pendingPromotedSessionIdRef.current = null;
      navigate('/workspace/gallery', { replace: true });
    }
  }, [embedded, forgetMissingSession, loadSessions, navigate, sessionId, shareMode]);

  const loadMessages = useCallback((id: string) => {
    const coalesceKey = `messages:${id}`;
    const cached = fetchCoalesceRef.current.get(coalesceKey);
    if (cached && Date.now() - cached.at < CHAT_FETCH_COALESCE_MS) {
      return cached.promise as Promise<ChatMessage[]>;
    }
    const promise = api
      .get<ChatMessage[]>(`/api/chat/sessions/${id}/messages?tenant_id=${tenantId}`)
      .then((rows) => {
        const slot = getSlot(id);
        slot.serverMessages = attachTurnIdsToServerMessages(rows, slot.realtimeMessages);
        const stream = getStreamSlot(id);
        if (stream.loading) {
          const hasCompletedAssistant = stream.turnId ? hasAssistantMessageForTurn(slot, stream.turnId) : false;
          if (hasCompletedAssistant) {
            clearStreamSlot(id, true);
          }
        }
        pruneRealtime(id);
        notifyStore();
        return rows;
      })
      .catch((error) => {
        if (isMissingChatSessionError(error)) {
          handleMissingSession(id);
          return [];
        }
        notifyRequestError('messages', error, '消息加载失败');
        return [];
      });
    fetchCoalesceRef.current.set(coalesceKey, { promise, at: Date.now() });
    return promise;
  }, [clearStreamSlot, getSlot, getStreamSlot, handleMissingSession, notifyRequestError, notifyStore, pruneRealtime, tenantId]);

  const loadTraces = useCallback((id: string) => {
    const coalesceKey = `trace:${id}`;
    const cached = fetchCoalesceRef.current.get(coalesceKey);
    if (cached && Date.now() - cached.at < CHAT_FETCH_COALESCE_MS) {
      return cached.promise as Promise<void>;
    }
    const promise = api
      .get<TurnTraceRead[]>(`/api/chat/sessions/${id}/trace?tenant_id=${tenantId}`)
      .then((rows) => {
        const slot = getSlot(id);
        const stream = getStreamSlot(id);
        const locallyCancelled = locallyCancelledSessionIdsRef.current.has(id);
        let recoveredRunningTurnId = '';
        let storeChanged = false;
        let streamChanged = false;
        rows.forEach((row) => {
          const hasFinalAssistant = hasAssistantMessageForTurn(slot, row.turn_id);
          const hasAssistantCarrier = hasAssistantCarrierForTurn(slot, row.turn_id);
          const traceLines = row.lines.map((line) => ({
            id: line.id,
            kind: line.kind,
            text: line.text,
            detail: line.detail || undefined,
            code: line.code || undefined,
            language: line.language || undefined,
            output: line.output || undefined,
            outputLanguage: line.outputLanguage || undefined,
            outputTitle: line.outputTitle || undefined,
            state: line.state,
            depth: typeof line.depth === 'number' ? line.depth : undefined,
            collapsible: Boolean(line.collapsible || line.code || line.output),
            durationMs: typeof line.duration_ms === 'number' ? line.duration_ms : undefined,
          }));
          let mergedTrace = mergeTurnTraceSnapshot(turnTraceRef.current.get(row.turn_id), {
            lines: traceLines,
            startedAt: parseMessageTime(row.started_at) || Date.now(),
            completedAt: row.completed_at ? parseMessageTime(row.completed_at) : undefined,
            durationMs: typeof row.duration_ms === 'number' ? row.duration_ms : undefined,
            firstTokenMs: typeof row.first_token_ms === 'number' ? row.first_token_ms : undefined,
          });
          const activeStreamTurn = stream.loading && stream.turnId === row.turn_id;
          const recoverableRunningTrace = (
            !locallyCancelled
            && !hasFinalAssistant
            && !mergedTrace.completedAt
            && (
              activeStreamTurn
              || isRecoverableRunningTrace({
                completed_at: row.completed_at,
                lines: mergedTrace.lines,
                started_at: row.started_at,
              })
            )
          );
          const staleOpenTrace = (
            !mergedTrace.completedAt
            && mergedTrace.lines.length > 0
            && !recoverableRunningTrace
            && !hasAssistantCarrier
          );
          if (staleOpenTrace) {
            mergedTrace = {
              ...mergedTrace,
              lines: mergedTrace.lines.map((line) => (
                line.state === 'running' ? { ...line, state: 'completed' as const } : line
              )),
              completedAt: parseMessageTime(row.started_at) || Date.now(),
            };
          }
          turnTraceRef.current.set(row.turn_id, mergedTrace);
          if (recoverableRunningTrace) {
            recoveredRunningTurnId = row.turn_id;
          } else if ((row.completed_at || staleOpenTrace) && mergedTrace.lines.length > 0 && !hasAssistantCarrier) {
            storeChanged = upsertTraceStatusPlaceholder(slot, id, row.turn_id) || storeChanged;
            if (staleOpenTrace) {
              setExpandedTraceIds((expanded) => (expanded.includes(row.turn_id) ? expanded : [...expanded, row.turn_id]));
            }
          }
        });
        if (
          !recoveredRunningTurnId
          && !locallyCancelled
          && stream.loading
          && stream.turnId
          && !hasAssistantMessageForTurn(slot, stream.turnId)
        ) {
          const activeTrace = turnTraceRef.current.get(stream.turnId);
          const hasVisibleActiveTrace = Boolean(activeTrace?.lines.some((line) => (
            !line.provisional && !line.placeholder && Boolean(normalizeMessageText(line.text))
          )));
          recoveredRunningTurnId = stream.turnId;
          if (hasVisibleActiveTrace) {
            storeChanged = upsertStreamingTracePlaceholder(slot, id, stream.turnId) || storeChanged;
          }
        }
        if (recoveredRunningTurnId) {
          streamChanged = streamChanged || stream.turnId !== recoveredRunningTurnId || !stream.loading || !stream.phase;
          stream.turnId = recoveredRunningTurnId;
          stream.loading = true;
          stream.phase = stream.phase || '正在思考';
          const recoveredTrace = turnTraceRef.current.get(recoveredRunningTurnId);
          const hasVisibleTrace = Boolean(recoveredTrace?.lines.some((line) => (
            !line.provisional && !line.placeholder && Boolean(normalizeMessageText(line.text))
          )));
          if (hasVisibleTrace) {
            storeChanged = upsertStreamingTracePlaceholder(slot, id, recoveredRunningTurnId) || storeChanged;
          }
          setExpandedTraceIds((expanded) => (expanded.includes(recoveredRunningTurnId) ? expanded : [...expanded, recoveredRunningTurnId]));
        } else if (stream.turnId && !stream.loading) {
          streamChanged = true;
          stream.turnId = null;
          stream.phase = '';
        }
        setRunningTurn((current) => {
          if (recoveredRunningTurnId) {
            const next = { sessionId: id, turnId: recoveredRunningTurnId };
            return current?.sessionId === next.sessionId && current.turnId === next.turnId ? current : next;
          }
          return current?.sessionId === id ? null : current;
        });
        if (storeChanged) notifyStore();
        if (storeChanged || streamChanged) notifyStream();
        notifyTrace();
      })
      .catch((error) => {
        if (isMissingChatSessionError(error)) {
          handleMissingSession(id);
          return;
        }
        notifyRequestError('trace', error, '轨迹加载失败');
      });
    fetchCoalesceRef.current.set(coalesceKey, { promise, at: Date.now() });
    return promise;
  }, [getSlot, getStreamSlot, handleMissingSession, notifyRequestError, notifyStore, notifyStream, notifyTrace, tenantId]);

  const stopTerminalTurnSync = useCallback((sessionIdToStop: string, turnIdToStop: string) => {
    const key = `${sessionIdToStop}:${turnIdToStop}`;
    const existing = terminalTurnSyncRef.current.get(key);
    if (existing?.timer) {
      window.clearTimeout(existing.timer);
    }
    terminalTurnSyncRef.current.delete(key);
  }, []);

  const syncTurnUntilAssistant = useCallback((targetSessionId: string, targetTurnId: string) => {
    if (!targetSessionId || !targetTurnId || isDraftConversationKey(targetSessionId)) return;
    const key = `${targetSessionId}:${targetTurnId}`;
    const existing = terminalTurnSyncRef.current.get(key);
    const startedAt = existing?.startedAt || Date.now();
    if (existing?.timer) {
      window.clearTimeout(existing.timer);
    }
    const run = () => {
      Promise.all([
        loadMessages(targetSessionId),
        loadTraces(targetSessionId),
        loadSessions(),
      ]).finally(() => {
        const slot = getSlot(targetSessionId);
        if (hasAssistantMessageForTurn(slot, targetTurnId)) {
          stopTerminalTurnSync(targetSessionId, targetTurnId);
          const stream = getStreamSlot(targetSessionId);
          if (stream.turnId === targetTurnId || stream.cancelledTurnId === targetTurnId) {
            clearStreamSlot(targetSessionId, true);
          }
          return;
        }
        if (Date.now() - startedAt >= CHAT_STREAM_IDLE_TIMEOUT_MS) {
          stopTerminalTurnSync(targetSessionId, targetTurnId);
          return;
        }
        // 指数退避：0.9s → 2s → 4s → 5s 封顶，避免卡住时每 900ms 打满 messages+trace+sessions。
        const elapsed = Date.now() - startedAt;
        const delay = elapsed < 4000 ? 900 : elapsed < 12000 ? 2000 : elapsed < 24000 ? 4000 : 5000;
        const timer = window.setTimeout(run, delay);
        terminalTurnSyncRef.current.set(key, { startedAt, timer });
      });
    };
    terminalTurnSyncRef.current.set(key, { startedAt, timer: null });
    run();
  }, [
    getSlot,
    getStreamSlot,
    clearStreamSlot,
    loadMessages,
    loadSessions,
    loadTraces,
    stopTerminalTurnSync,
  ]);

  const loadHandoffs = useCallback(() => {
    if (!auth) return Promise.resolve();
    setHandoffsLoading(true);
    return api
      .get<HumanHandoffRead[]>(`/api/chat/handoffs?tenant_id=${tenantId}&status=pending`)
      .then((rows) => {
        setHandoffs(rows);
        // 新出现的待回答弹桌面通知。内部按 handoff id 去重（localStorage），
        // 所以每 15s 的重复轮询不会反复弹；未授权时它自己会安静返回 0。
        // 点通知直接打开待回答弹窗——用户此刻要处理的就是这些条目。
        notifyNewHandoffs(rows, () => setShowHandoffInbox(true));
      })
      .catch((error) => {
        notifyRequestError('handoffs', error, '待回答加载失败');
      })
      .finally(() => setHandoffsLoading(false));
  }, [auth, notifyRequestError, tenantId]);

  const clearHandoffDraft = useCallback((handoffId: string) => {
    setHandoffReplies((prev) => {
      const next = { ...prev };
      delete next[handoffId];
      return next;
    });
    setHandoffAttachments((prev) => {
      const next = { ...prev };
      delete next[handoffId];
      return next;
    });
  }, []);

  const replyToHandoff = useCallback(async (
    handoff: HumanHandoffRead,
    reply: string,
    attachments: ChatAttachmentRead[] = [],
  ): Promise<boolean> => {
    try {
      await api.post<HumanHandoffRead>(`/api/chat/handoffs/${handoff.id}/reply`, {
        tenant_id: tenantId,
        reply,
        ...(attachments.length ? { attachments } : {}),
      });
      // 只有 SOP 节点触发的转人工会恢复流程；普通转人工的人工回复就是最终答复，
      // 后端不会再跑一轮，提示文案要跟着区分，免得等一个永远不来的追问。
      notify.success(
        handoff.trigger_skill_id || handoff.trigger_step_id
          ? '已回复，原会话会继续执行'
          : '已回复，用户已在会话中收到',
      );
      setHandoffs((rows) => rows.filter((item) => item.id !== handoff.id));
      clearHandoffDraft(handoff.id);
      // 回复完这条待回答就没了收件箱的活儿：弹窗直接关掉，别让 owner 对着
      // 一个「暂无待回答消息」的空壳再点一次关闭（线上反馈的原话）。
      setShowHandoffInbox(false);
      loadSessions();
      getSlot(handoff.session_id);
      void loadMessages(handoff.session_id);
      void loadTraces(handoff.session_id);
      return true;
    } catch (error) {
      if (isAuthError(error)) {
        redirectToLogin();
        return false;
      }
      notify.error(error instanceof Error ? error.message : '回复失败');
      return false;
    }
  }, [clearHandoffDraft, getSlot, loadMessages, loadSessions, loadTraces, redirectToLogin, tenantId]);

  /** 待回答卡片里选文件：与对话输入框共用同一套上传 + PDF 解析轮询。 */
  const uploadHandoffFiles = useCallback((handoffId: string, files: File[]) => {
    const validFiles = files.filter((file) => file.size > 0);
    if (!validFiles.length) return;
    validFiles.forEach((file) => {
      const uploadKey = `handoff_${handoffId}_${Date.now()}_${Math.random().toString(16).slice(2)}`;
      const controller = new AbortController();
      handoffUploadControllersRef.current.set(uploadKey, controller);
      setHandoffAttachments((prev) => ({
        ...prev,
        [handoffId]: [...(prev[handoffId] || []), pendingComposerAttachment(uploadKey, file)],
      }));
      const replace = (next: ComposerAttachment) => {
        setHandoffAttachments((prev) => ({
          ...prev,
          [handoffId]: (prev[handoffId] || []).map((item) =>
            item.uploadKey === uploadKey ? next : item,
          ),
        }));
      };
      void uploadAttachment({
        tenantId,
        file,
        uploadKey,
        signal: controller.signal,
        onAttachment: replace,
        onError: (message) => {
          setHandoffAttachments((prev) => ({
            ...prev,
            [handoffId]: (prev[handoffId] || []).map((item) => (
              item.uploadKey === uploadKey
                ? { ...item, uploadStatus: 'error', error: message }
                : item
            )),
          }));
        },
      }).finally(() => {
        handoffUploadControllersRef.current.delete(uploadKey);
      });
    });
  }, [tenantId]);

  const removeHandoffAttachment = useCallback((handoffId: string, uploadKey: string) => {
    handoffUploadControllersRef.current.get(uploadKey)?.abort();
    handoffUploadControllersRef.current.delete(uploadKey);
    setHandoffAttachments((prev) => ({
      ...prev,
      [handoffId]: (prev[handoffId] || []).filter((item) => item.uploadKey !== uploadKey),
    }));
  }, []);

  const submitHandoffReply = useCallback((handoff: HumanHandoffRead) => {
    const reply = (handoffReplies[handoff.id] || '').trim();
    const drafts = handoffAttachments[handoff.id] || [];
    const attachments = readyAttachmentsOf(drafts);
    if (!reply && !attachments.length) {
      notify.warning('请输入回复内容或添加附件');
      return;
    }
    if (drafts.some((item) => item.uploadStatus === 'uploading')) {
      notify.warning('附件还在上传，请稍候');
      return;
    }
    if (reply && !ensureModelAvailable()) return;
    void replyToHandoff(handoff, reply, attachments);
  }, [ensureModelAvailable, handoffAttachments, handoffReplies, replyToHandoff]);

  // 「无需回答」：这条转人工不需要人接了（用户自己解决了 / 已在别处答过），
  // 关掉 handoff 并把它从待回答收件箱移除，不给会话追加任何消息。
  const dismissHandoff = useCallback(async (handoff: HumanHandoffRead): Promise<boolean> => {
    try {
      await api.post<HumanHandoffRead>(`/api/chat/handoffs/${handoff.id}:dismiss`, {
        tenant_id: tenantId,
        reason: 'owner_dismissed',
      });
      notify.success('已标记无需回答，该条已移出待回答');
      setHandoffs((rows) => rows.filter((item) => item.id !== handoff.id));
      clearHandoffDraft(handoff.id);
      loadSessions();
      getSlot(handoff.session_id);
      void loadMessages(handoff.session_id);
      return true;
    } catch (error) {
      if (isAuthError(error)) {
        redirectToLogin();
        return false;
      }
      notify.error(error instanceof Error ? error.message : '标记失败');
      return false;
    }
  }, [clearHandoffDraft, getSlot, loadMessages, loadSessions, redirectToLogin, tenantId]);

  const openHandoffInbox = useCallback(() => {
    setShowHandoffInbox(true);
    void loadHandoffs();
  }, [loadHandoffs]);

  // 桌面通知权限。浏览器只允许在用户手势里申请，所以申请动作挂在「待回答」
  // 弹窗的按钮上；轮询路径绝不自己弹权限框（会被静默拒绝且不再给机会）。
  const [handoffNotificationState, setHandoffNotificationState] = useState<HandoffNotificationSupport>(
    () => handoffNotificationSupport(),
  );
  const enableHandoffNotifications = useCallback(async () => {
    const next = await requestHandoffNotificationPermission();
    setHandoffNotificationState(next);
    if (next === 'granted') {
      notify.success('已开启待回答提醒：切到别的标签也会收到系统通知');
      // 立刻把当前已有但还没提醒过的补一遍，免得「开了却没反应」。
      void loadHandoffs();
    } else if (next === 'denied') {
      notify.warning('浏览器已拒绝通知权限，请在地址栏左侧的站点设置里手动允许');
    }
    return next;
  }, [loadHandoffs]);

  const appendRealtime = useCallback((id: string, messageItem: ChatMessage) => {
    const slot = getSlot(id);
    const existingIndex = messageItem.role === 'assistant'
      ? slot.realtimeMessages.findIndex((item) => sameRoleTurn(item, messageItem))
      : -1;
    if (existingIndex >= 0) {
      const nextMessages = [...slot.realtimeMessages];
      nextMessages[existingIndex] = {
        ...nextMessages[existingIndex],
        ...messageItem,
        id: messageItem.id,
        created_at: nextMessages[existingIndex].created_at || messageItem.created_at,
      };
      slot.realtimeMessages = nextMessages.slice(-200);
    } else {
      slot.realtimeMessages = [...slot.realtimeMessages, messageItem].slice(-200);
    }
    notifyStore();
  }, [getSlot, notifyStore]);

  const appendQueuedTurnPreview = useCallback((turn: PreparedChatTurn) => {
    appendRealtime(turn.conversationId, queuedTurnPreview(turn));
  }, [appendRealtime]);

  const removeQueuedTurnPreview = useCallback((turn: PreparedChatTurn) => {
    const slot = getSlot(turn.conversationId);
    const nextMessages = slot.realtimeMessages.filter((item) => item.id !== `queued_${turn.turnId}`);
    if (nextMessages.length === slot.realtimeMessages.length) return;
    slot.realtimeMessages = nextMessages;
    notifyStore();
  }, [getSlot, notifyStore]);

  const enqueuePreparedTurn = useCallback((turn: PreparedChatTurn) => {
    queuedTurnsRef.current = [...queuedTurnsRef.current, turn];
    const persisted = persistQueuedTurns();
    appendQueuedTurnPreview(turn);
    notifyQueue();
    notify.info('已加入发送队列');
    if (!persisted) {
      notify.warning('排队内容过大，刷新页面后可能无法恢复');
    }
  }, [appendQueuedTurnPreview, notifyQueue, persistQueuedTurns]);

  const removeQueuedTurn = useCallback((turnId: string) => {
    if (!turnId) return;
    const queuedTurn = queuedTurnsRef.current.find((turn) => turn.turnId === turnId);
    if (!queuedTurn) return;
    queuedTurnsRef.current = queuedTurnsRef.current.filter((turn) => turn.turnId !== turnId);
    persistQueuedTurns();
    removeQueuedTurnPreview(queuedTurn);
    notifyQueue();
  }, [notifyQueue, persistQueuedTurns, removeQueuedTurnPreview]);

  useEffect(() => {
    if (queuedTurnPreviewsRestoredRef.current) return;
    queuedTurnPreviewsRestoredRef.current = true;
    queuedTurnsRef.current.forEach(appendQueuedTurnPreview);
    if (queuedTurnsRef.current.length > 0) notifyQueue();
  }, [appendQueuedTurnPreview, notifyQueue]);

  const updateMessageFeedback = useCallback((
    id: string,
    messageId: string,
    rating: ChatMessage['feedback_rating'],
  ) => {
    const slot = getSlot(id);
    const update = (item: ChatMessage) => (item.id === messageId ? { ...item, feedback_rating: rating } : item);
    slot.serverMessages = slot.serverMessages.map(update);
    slot.realtimeMessages = slot.realtimeMessages.map(update);
    notifyFeedback();
  }, [getSlot, notifyFeedback]);

  const updateStreaming = useCallback((id: string, text: string, turnId?: string, force = false) => {
    const slot = getSlot(id);
    const stream = getStreamSlot(id);
    const activeTurnId = turnId || stream.turnId || undefined;
    const streamId = streamingMessageId(id, activeTurnId);
    // 流式气泡也带「由 X 回答」的归属，否则转接后那几十秒与普通员工表现不一致
    // （服务端只在最终答案消息里写 metadata.dispatch，草稿气泡得自己补）。
    const dispatchInfo = activeTurnId ? turnDispatchRef.current.get(activeTurnId) : undefined;
    const draftStreamingMessage: ChatMessage = {
      id: streamId,
      turnId: activeTurnId,
      role: 'assistant',
      content: text,
      created_at: timestampAfterMessage(latestUserMessageForTurn(slot, activeTurnId)),
      isStreaming: true,
      ...(dispatchInfo ? { metadata: { dispatch: { ...dispatchInfo } } } : {}),
    };
    const aliasMap = buildTurnAliasMap([...slot.serverMessages, ...slot.realtimeMessages, draftStreamingMessage]);
    const activeCanonicalTurnId = canonicalTurnIdForValue(activeTurnId, aliasMap);
    const index = slot.realtimeMessages.findIndex((item) => (
      item.id === streamId
      || (
        isStreamingMessageId(item.id, id)
        && activeCanonicalTurnId
        && canonicalMessageTurnId(item, aliasMap) === activeCanonicalTurnId
      )
    ));
    const hasVisibleText = Boolean(normalizeMessageText(text));
    if (!hasVisibleText || (!force && !hasRenderableStreamingText(text))) {
      if (index >= 0 && normalizeMessageText(slot.realtimeMessages[index].content)) {
        slot.realtimeMessages = [...slot.realtimeMessages];
        slot.realtimeMessages[index] = {
          ...slot.realtimeMessages[index],
          content: '',
          isStreaming: true,
        };
        notifyStore();
      }
      return;
    }
    const previousMessage = index >= 0 ? slot.realtimeMessages[index] : undefined;
    const previousCanonicalTurnId = previousMessage ? canonicalMessageTurnId(previousMessage, aliasMap) : undefined;
    const previousCreatedAt = previousMessage && previousCanonicalTurnId === activeCanonicalTurnId
      ? previousMessage.created_at
      : undefined;
    const streamingMessage: ChatMessage = {
      ...draftStreamingMessage,
      created_at: previousCreatedAt || draftStreamingMessage.created_at,
    };
    if (activeTurnId) {
      slot.realtimeMessages = slot.realtimeMessages.filter((item) => (
        item.id === streamId
        || !(
          item.role === 'assistant'
          && activeCanonicalTurnId
          && canonicalMessageTurnId(item, aliasMap) === activeCanonicalTurnId
          && !hasServerMessageForTurn(item, slot.serverMessages)
        )
      ));
    }
    const streamIndex = slot.realtimeMessages.findIndex((item) => item.id === streamId);
    if (streamIndex >= 0) {
      const previous = slot.realtimeMessages[streamIndex];
      if (
        previous.turnId === streamingMessage.turnId
        && previous.content === streamingMessage.content
        && previous.isStreaming === streamingMessage.isStreaming
      ) {
        return;
      }
      slot.realtimeMessages = [...slot.realtimeMessages];
      slot.realtimeMessages[streamIndex] = streamingMessage;
    } else {
      slot.realtimeMessages = [...slot.realtimeMessages, streamingMessage];
    }
    notifyStore();
  }, [getSlot, getStreamSlot, notifyStore]);

  const ensureStreamingTraceMessage = useCallback((id: string, turnId?: string | null) => {
    if (!turnId) return;
    const stream = getStreamSlot(id);
    if (!stream.loading) return;
    const trace = turnTraceRef.current.get(turnId);
    const hasVisibleTrace = Boolean(trace?.lines.some((line) => (
      !line.provisional && !line.placeholder && Boolean(normalizeMessageText(line.text))
    )));
    if (hasRenderableStreamingText(stream.accumulated)) {
      updateStreaming(id, stream.accumulated, turnId);
      return;
    }
    if (!hasVisibleTrace) return;
    if (upsertStreamingTracePlaceholder(getSlot(id), id, turnId)) {
      notifyStore();
    }
  }, [getSlot, getStreamSlot, notifyStore, updateStreaming]);

  const flushStreaming = useCallback((id: string) => {
    const stream = getStreamSlot(id);
    if (stream.timer) {
      window.clearTimeout(stream.timer);
      stream.timer = null;
    }
    if (stream.accumulated) {
      updateStreaming(id, stream.accumulated, stream.turnId || undefined, true);
    }
  }, [getStreamSlot, updateStreaming]);

  const finalizeStreaming = useCallback((id: string) => {
    flushStreaming(id);
    const slot = getSlot(id);
    const stream = getStreamSlot(id);
    const activeTurnId = stream.turnId || undefined;
    const streamId = streamingMessageId(id, activeTurnId);
    let index = slot.realtimeMessages.findIndex((item) => item.id === streamId);
    if (index < 0 && activeTurnId) {
      index = slot.realtimeMessages.findIndex((item) => (
        isStreamingMessageId(item.id, id)
        && effectiveMessageTurnId(item) === activeTurnId
      ));
    }
    if (index >= 0) {
      const streamMessage = slot.realtimeMessages[index];
      const streamTurnId = effectiveMessageTurnId(streamMessage);
      const streamMessageId = streamMessage.id;
      if (!normalizeMessageText(streamMessage.content)) {
        // 没有可见正文（只有 trace 占位 / 空草稿）：直接删掉，别留空气泡。
        slot.realtimeMessages = slot.realtimeMessages.filter((item) => item.id !== streamMessageId);
      } else {
        // 有正文：**一律转成非流式 final 继续展示，不要因为「服务端已有同轮答案」
        // 就立刻删除**。
        //
        // 服务端答案确实可能已经落库了（多智能体路径下子 turn 收尾时就写了），
        // 但前端 `serverMessages` 要等 stream_end 分支里 `setTimeout(...,250)` 的
        // `loadMessages` 回来才更新（远程库单程 ~10ms、还要串几次请求）。立刻删
        // 就产生一段「答案瞬间消失 → 两三秒后又出现」的空窗（真实踩过）。
        //
        // 转 final 后无需担心重复：等 `serverMessages` 到位，
        // `shouldKeepRealtimeMessage` 里的 `hasServerMessageForTurn` 会自然把这条
        // 过滤掉，等于原子替换，全程无空窗。
        const finalMessage: ChatMessage = {
          ...streamMessage,
          id: streamTurnId ? `__final_${id}_${streamTurnId}` : `text_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
          isStreaming: false,
        };
        const nextMessages = slot.realtimeMessages.filter((item, itemIndex) => (
          itemIndex === index
          || !(streamTurnId && item.role === 'assistant' && effectiveMessageTurnId(item) === streamTurnId)
        ));
        const nextIndex = nextMessages.findIndex((item) => item.id === streamMessageId);
        if (nextIndex >= 0) {
          nextMessages[nextIndex] = finalMessage;
        } else {
          nextMessages.push(finalMessage);
        }
        slot.realtimeMessages = nextMessages;
      }
    }
    stream.accumulated = '';
    stream.turnId = null;
    notifyStore();
  }, [flushStreaming, getSlot, getStreamSlot, notifyStore]);

  useEffect(() => {
    if (!auth) {
      if (!anonymous) redirectToLogin();
      return;
    }
    loadSessions();
  }, [anonymous, auth, loadSessions, redirectToLogin]);

  useEffect(() => {
    if (!auth || !documentVisible) return;
    // 空闲降频：无本地运行中轮次时 15s 一轮，运行中保持 2.5s。
    // 注意：不要在这里立即调用 loadSessions —— loadSessions 依赖 input，
    // 每次击键都会重建本 effect，立即调用会演变成「每击键一刷」。
    const timer = window.setInterval(loadSessions, runningTurn ? SESSIONS_ACTIVE_POLL_INTERVAL_MS : SESSIONS_IDLE_POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [auth, documentVisible, loadSessions, runningTurn]);

  useEffect(() => {
    if (!auth) return;
    // 后台也要继续轮询（降频），否则切走标签时桌面通知永远不触发。
    // 不用 documentVisible 做守卫：那会让「最该提醒的时刻」恰好失效。
    void loadHandoffs();
    const timer = window.setInterval(() => {
      void loadHandoffs();
    }, documentVisible ? HANDOFF_POLL_INTERVAL_MS : HANDOFF_POLL_INTERVAL_HIDDEN_MS);
    return () => window.clearInterval(timer);
  }, [auth, documentVisible, loadHandoffs]);

  /**
   * 租户级界面配置（三个调用明细开关等）。
   *
   * 只拉一次是不够的：用户在「超级管理员 → 界面配置」里改完开关回到对话页，
   * 期望是立刻生效。历史实现只在挂载时请求一次，且失败被 `.catch(() => undefined)`
   * 静默吞掉 —— 拉取一旦失败（401 过期、后端刚重启、网关抖动），界面就永远停在
   * 初始值的「全开」，于是「关闭了显示调用明细却仍然显示一堆步骤」。
   *
   * 所以这里做两件事：
   * 1. 页面回到前台 / 窗口重新获得焦点时重新拉取（改完配置切回来就生效）；
   * 2. 监听配置页写入的跨标签页信号，保存后立刻重取。
   */
  const refreshUiConfig = useCallback(async () => {
    if (!auth) return;
    try {
      const next = await api.get<UIConfigRead>(`/api/chat/ui-config?tenant_id=${tenantId}`);
      setUiConfig(next);
    } catch {
      // 这里**刻意**不提示、也不把 uiConfig 改成保守值：
      // 拉取失败时界面停在初始值（三开关全开）与「租户真的全开」无法区分，
      // 但静默降级为「全关」会把本来该显示的执行记录也一起藏起来，后果更糟。
      // 真正的修法是让失败可恢复 —— 下面的 visibilitychange / focus / storage
      // 三条通路都会重试，用户改完配置切回页面就能拿到新值。
    }
  }, [auth, tenantId]);

  useEffect(() => {
    void refreshUiConfig();
  }, [refreshUiConfig]);

  /**
   * 回到前台 / 窗口重新聚焦时补拉一次配置。
   *
   * 这里不判断 `uiConfigLoadedRef`：配置本身可能在别的标签页被改过，
   * 无条件重拉一次成本极低（一个 GET），换来的是「改完切回对话页就生效」。
   */
  useEffect(() => {
    if (!auth) return;
    const onVisible = () => {
      if (!document.hidden) void refreshUiConfig();
    };
    const onFocus = () => void refreshUiConfig();
    /**
     * 配置页保存后会写一条 localStorage 标记，这里收到 storage 事件就重取。
     * `storage` 只在**其他**标签页写入时触发 —— 设置页与对话页通常不在同一
     * 标签页，所以这条通路正是「改完切回对话页立刻生效」的关键。
     */
    const onConfigUpdated = (event: StorageEvent) => {
      if (event.key === UI_CONFIG_UPDATED_STORAGE_KEY) void refreshUiConfig();
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onFocus);
    window.addEventListener('storage', onConfigUpdated);
    return () => {
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('storage', onConfigUpdated);
    };
  }, [auth, refreshUiConfig]);

  useEffect(() => {
    if (sessionId) {
      pendingPromotedSessionIdRef.current = null;
    }
  }, [sessionId]);

  useEffect(() => {
    if (!sessionId) return;
    void loadMessages(sessionId).finally(() => {
      void loadTraces(sessionId);
    });
  }, [loadMessages, loadTraces, sessionId]);

  useEffect(() => {
    if (!sessionId || runningTurn?.sessionId !== sessionId || !documentVisible) return;
    const timer = window.setInterval(() => {
      void loadMessages(sessionId).finally(() => {
        void loadTraces(sessionId);
      });
    }, 1500);
    return () => window.clearInterval(timer);
  }, [documentVisible, loadMessages, loadTraces, runningTurn?.sessionId, sessionId]);

  useEffect(() => {
    if (!sessionId) return;
    const session = sessions.find((item) => item.id === sessionId);
    if (session) {
      markSessionRead(sessionId, session.updated_at);
    }
  }, [markSessionRead, sessionId, sessions]);

  useLayoutEffect(() => {
    const conversationChanged = activeConversationId !== lastActiveConversationIdRef.current;
    lastActiveConversationIdRef.current = activeConversationId;
    const messageCountChanged = displayedMessages.length !== lastDisplayedMessageCountRef.current;
    lastDisplayedMessageCountRef.current = displayedMessages.length;
    if (conversationChanged) {
      isChatStickyToBottomRef.current = true;
      scrollChatToBottom({ preserveShortContentTop: !currentTraceRunning, force: true });
      return;
    }
    if (messageCountChanged && isChatStickyToBottomRef.current) {
      scrollChatToBottom();
    }
  }, [activeConversationId, currentTraceRunning, displayedMessages.length, scrollChatToBottom]);

  useEffect(() => {
    if (!currentTraceRunning) return;
    if (!isChatStickyToBottomRef.current) return;
    scrollChatToBottom();
  }, [currentTraceRunning, scrollChatToBottom, streamTick, traceTick]);

  useEffect(() => () => {
    streamRef.current.forEach((slot) => {
      if (slot.timer) window.clearTimeout(slot.timer);
    });
    terminalTurnSyncRef.current.forEach((slot) => {
      if (slot.timer) window.clearTimeout(slot.timer);
    });
    terminalTurnSyncRef.current.clear();
  }, []);

  const openRename = useCallback((session: ChatSession) => {
    setRenameSession(session);
    setRenameTitle(session.title || session.summary || session.last_agent_question || '');
  }, []);

  const saveRename = useCallback(async () => {
    if (!renameSession || savingRename) return;
    const title = renameTitle.trim();
    if (!title) {
      notify.warning('请输入会话名称');
      return;
    }
    // 之前这里没有 try/catch：接口失败会变成 unhandled rejection，弹窗不关也没有提示，
    // 用户只会觉得「点了没反应」；同时 Enter 连按会重复发 PUT。两者一起修掉。
    setSavingRename(true);
    try {
      const updated = await api.put<ChatSession>(`/api/chat/sessions/${renameSession.id}`, {
        tenant_id: tenantId,
        title,
      });
      setSessions((items) => items.map((item) => (item.id === updated.id ? updated : item)));
      setRenameSession(null);
      setRenameTitle('');
      notify.success('已重命名');
    } catch (error) {
      if (isAuthError(error)) {
        redirectToLogin();
        return;
      }
      notify.error(error instanceof Error ? error.message : '重命名失败');
    } finally {
      setSavingRename(false);
    }
  }, [redirectToLogin, renameSession, renameTitle, savingRename, tenantId]);

  const requestDelete = useCallback((session: ChatSession) => {
    setPendingDelete(session);
  }, []);

  const confirmDeleteSession = useCallback(async () => {
    const target = pendingDelete;
    if (!target || deletingSession) return;
    setDeletingSession(true);
    const stream = getStreamSlot(target.id);
    stream.abortController?.abort();
    streamRef.current.delete(target.id);
    storeRef.current.delete(target.id);
    try {
      await api.delete(`/api/chat/sessions/${target.id}?tenant_id=${tenantId}`);
      forgetMissingSession(target.id);
      if (target.id === sessionId) {
        navigate(CHAT_BASE_PATH);
      }
      // 成功才收弹窗：失败时把目标留在弹窗里，用户可以直接重试。
      setPendingDelete(null);
      notify.success('已删除');
    } catch (error) {
      if (isAuthError(error)) {
        redirectToLogin();
        return;
      }
      notify.error(error instanceof Error ? error.message : '删除失败');
    } finally {
      setDeletingSession(false);
    }
  }, [deletingSession, forgetMissingSession, getStreamSlot, navigate, pendingDelete, redirectToLogin, sessionId, tenantId]);

  const abortStream = useCallback(() => {
    if (!activeConversationId) return;
    const stream = getStreamSlot(activeConversationId);
    if (!stream.loading && stream.cancelledTurnId) return;
    const cancelledTurnId = stream.turnId || (
      runningTurn?.sessionId === activeConversationId ? runningTurn.turnId : null
    );
    const controller = stream.abortController;
    locallyCancelledSessionIdsRef.current.add(activeConversationId);
    const releaseLocalCancellation = () => {
      locallyCancelledSessionIdsRef.current.delete(activeConversationId);
      if (isDraftConversationKey(activeConversationId)) return;
      void loadMessages(activeConversationId);
      void loadTraces(activeConversationId);
      void loadSessions();
    };
    const cancelRequest = cancelledTurnId && !isDraftConversationKey(activeConversationId)
      ? api.postKeepalive(`/api/chat/sessions/${activeConversationId}/cancel`, {
          tenant_id: tenantId,
          turn_id: cancelledTurnId,
        }).catch(() => undefined)
      : Promise.resolve();
    if (cancelledTurnId) {
      upsertTraceLine(cancelledTurnId, {
        id: 'generation_stopped',
        kind: 'decision',
        text: '用户已停止生成',
        state: 'completed',
      });
      finishTrace(cancelledTurnId);
    }
    clearStreamSlot(activeConversationId, false);
    if (cancelledTurnId) {
      upsertTraceStatusPlaceholder(getSlot(activeConversationId), activeConversationId, cancelledTurnId);
      notifyStore();
    }
    const stoppedStream = getStreamSlot(activeConversationId);
    stoppedStream.cancelledTurnId = cancelledTurnId;
    setRunningTurn((current) => (current?.sessionId === activeConversationId ? null : current));
    notifyStream();
    const abortAfterCancel = () => {
      controller?.abort();
    };
    if (controller) {
      const cancelDeadline = new Promise<void>((resolve) => {
        window.setTimeout(resolve, 300);
      });
      void Promise.race([cancelRequest, cancelDeadline]).then(abortAfterCancel, abortAfterCancel);
    }
    void cancelRequest.finally(() => {
      window.setTimeout(releaseLocalCancellation, 180);
    });
  }, [
    activeConversationId,
    clearStreamSlot,
    finishTrace,
    getSlot,
    getStreamSlot,
    loadMessages,
    loadSessions,
    loadTraces,
    notifyStore,
    notifyStream,
    runningTurn,
    tenantId,
    upsertTraceLine,
  ]);

  const rateMessage = useCallback(async (item: ChatMessage, rating: 'up' | 'down') => {
    if (!sessionId) return;
    const previous = item.feedback_rating || null;
    const next = previous === rating ? null : rating;
    updateMessageFeedback(sessionId, item.id, next);
    try {
      if (next) {
        await api.post(`/api/chat/messages/${item.id}/feedback`, { tenant_id: tenantId, rating: next });
      } else {
        await api.delete(`/api/chat/messages/${item.id}/feedback?tenant_id=${tenantId}`);
      }
    } catch (error) {
      updateMessageFeedback(sessionId, item.id, previous);
      if (isAuthError(error)) {
        redirectToLogin();
        return;
      }
      notify.error(error instanceof Error ? error.message : '反馈提交失败');
    }
  }, [redirectToLogin, sessionId, tenantId, updateMessageFeedback]);

  const confirmScheduledTask = useCallback(async (draft: ScheduledTaskDraftRead, draftKey?: string) => {
    if (!sessionId) return;
    try {
      const saved = await api.post<ScheduledTaskRead>('/api/chat/scheduled-tasks', {
        tenant_id: tenantId,
        agent_id: draft.agent_id,
        title: draft.title,
        prompt: draft.prompt,
        description: draft.description,
        schedule_type: draft.schedule_type,
        schedule: draft.schedule,
        timezone: draft.timezone || getClientTimeZone(),
        rrule: draft.rrule,
        status: 'active',
        concurrency_policy: 'forbid',
        misfire_policy: 'coalesce',
        source_session_id: draft.source_session_id || sessionId,
        metadata: {
          created_from: 'chat_confirmation',
          confidence: draft.confidence,
          reason: draft.reason,
        },
      });
      const createdKey = draftKey || `session:${sessionId}`;
      setCreatedScheduledTasks((prev) => ({ ...prev, [createdKey]: saved }));
      setScheduledDrafts((prev) => {
        const next = { ...prev };
        delete next[sessionId];
        return next;
      });
      notify.success(`定时任务「${saved.title}」已启用`);
    } catch (error) {
      if (isAuthError(error)) {
        redirectToLogin();
        return;
      }
      notify.error(error instanceof Error ? error.message : '创建定时任务失败');
    }
  }, [redirectToLogin, sessionId, tenantId]);

  const dismissScheduledTaskDraft = useCallback((messageId?: string) => {
    if (!sessionId) return;
    setScheduledDrafts((prev) => {
      const next = { ...prev };
      delete next[sessionId];
      return next;
    });
    if (messageId) {
      setDismissedDraftMessageIds((prev) => (prev.includes(messageId) ? prev : [...prev, messageId]));
    }
  }, [sessionId]);

  const handleStreamEvent = useCallback((
    item: StreamEvent,
    baseSessionId: string,
    turnId: string,
    options?: { preserveExistingStreamTurn?: boolean },
  ) => {
    const eventSessionId = String(item.data.sessionId || baseSessionId);
    const traceTurnId = explicitStreamTurnId(item.data, turnId);
    const eventStream = getStreamSlot(eventSessionId);
    const ownsStreamTurn = Boolean(eventStream.turnId)
      && (eventStream.turnId === traceTurnId || eventStream.turnId === turnId);
    const shouldTouchStream = !options?.preserveExistingStreamTurn || ownsStreamTurn;
    const upsertVisibleTraceLine = (line: TraceLine) => {
      upsertTraceLine(traceTurnId, line);
      if (shouldTouchStream && traceTurnId) {
        ensureStreamingTraceMessage(eventSessionId, traceTurnId);
      }
    };
    if (item.event === 'session_created') return;
    if (item.event === 'heartbeat') return;
    if (item.event === 'session_title_summarized') {
      applySessionTitleSummary(eventSessionId, item.data.title);
      return;
    }
    if (item.event === 'scheduled_task_draft') {
      const draft = item.data as unknown as ScheduledTaskDraftRead;
      if (draft.should_create) {
        setScheduledDrafts((prev) => ({ ...prev, [eventSessionId]: draft }));
      }
      if (traceTurnId) {
        if (shouldTouchStream && eventStream.turnId !== traceTurnId) {
          eventStream.turnId = traceTurnId;
        }
        scheduledTaskTraceLines(draft).forEach(upsertVisibleTraceLine);
        finishTrace(traceTurnId);
        notifyStream();
      }
      return;
    }
    if (traceTurnId && !STREAM_TERMINAL_EVENTS.has(item.event)) {
      if (shouldTouchStream && eventStream.turnId !== traceTurnId) {
        eventStream.turnId = traceTurnId;
      }
    }
    if (item.event === 'router_decision') {
      upsertVisibleTraceLine(routerDecisionTraceLine(item.data));
      return;
    }
    if (item.event === 'dispatch_decision') {
      // 路由结论：把「准备转给谁」提前可视化，避免子 turn 那 20~30s 里界面一片空白。
      const action = typeof item.data.action === 'string' ? item.data.action : '';
      if (action === 'route') {
        const memberName = typeof item.data.member_name === 'string' ? item.data.member_name : '';
        const intent = typeof item.data.intent === 'string' ? item.data.intent : '';
        upsertVisibleTraceLine({
          id: 'dispatch_decision',
          kind: 'decision',
          text: memberName ? `转给 ${memberName}` : '转给对应同事',
          detail: intent || undefined,
          state: 'completed',
          icon: 'judge',
        });
      } else if (action === 'clarify' || action === 'reply') {
        upsertVisibleTraceLine({
          id: 'dispatch_decision',
          kind: 'decision',
          text: '没有匹配的同事，按兜底策略回答',
          state: 'completed',
          icon: 'judge',
        });
      }
      return;
    }
    if (item.event === 'dispatch_notice') {
      // 路由说完「已转交给 X」，成员答案随后才到。这里只落**一条独立气泡**，
      // 不带 isStreaming、也不带 dispatch（那是答案气泡的归属 chip 用的），
      // 所以它不会被当成「这一轮的答案」。刷新后由服务端消息的
      // metadata.dispatch_notice 还原成同一条（前端按 id 去重）。
      const memberName = typeof item.data.member_name === 'string' ? item.data.member_name : '';
      if (memberName && traceTurnId) {
        // 登记这一轮的归属：`updateStreaming` 造流式草稿气泡时靠它补
        // metadata.dispatch，让「由 X 回答」chip 在流式期间就可见。
        const dispatchEntry = {
          member_agent_id: typeof item.data.member_agent_id === 'string' ? item.data.member_agent_id : undefined,
          member_name: memberName,
          intent: typeof item.data.intent === 'string' ? item.data.intent : null,
          confidence: typeof item.data.confidence === 'number' ? item.data.confidence : null,
        };
        turnDispatchRef.current.set(traceTurnId, dispatchEntry);
        // 流式槽的 turnId 有时还是本地 `turn_xxx`（服务端 id 尚未回填），
        // 两个键都登记一份，免得 chip 在 id 切换的空档里丢掉。
        const clientTurnId = typeof item.data.client_turn_id === 'string' ? item.data.client_turn_id : '';
        if (clientTurnId && clientTurnId !== traceTurnId) {
          turnDispatchRef.current.set(clientTurnId, dispatchEntry);
        }
        const slot = getSlot(eventSessionId);
        // 实时这条和服务端那条 id 不同（服务端是 msg_xxx），所以不能用 id 去重。
        // 判重口径：同一轮里已有转接通知就不再追加——否则刷新/回放会叠出两条。
        //
        // **必须走 alias 归一**（真实踩过）：`dispatch_notice` 会从两条路各来一次
        // （SSE 实时 + pollScheduledSessionEvents 回放），而两次拿到的 turn id
        // 可能一个是本地 `turn_xxx`、一个是服务端 `msg_xxx`。以前直接用
        // `turnId === traceTurnId` 比较 → 认不出同一轮 → 叠出两条「已转交给 X」
        // 气泡（截图确认）。这里改成 canonical turn id 比较，并同时匹配
        // client_turn_id（两个 id 之间的桥梁就是它）。
        const dupAliasMap = buildTurnAliasMap([
          ...slot.serverMessages,
          ...slot.realtimeMessages,
          { id: `notice_probe_${traceTurnId}`, turnId: traceTurnId, role: 'assistant', content: '', created_at: new Date().toISOString() } as ChatMessage,
        ]);
        const canonicalTraceTurnId = canonicalTurnIdForValue(traceTurnId, dupAliasMap);
        // 判重必须**四路都认**：原始 turnId、client_turn_id、双方互指的 client_turn_id、
        // 以及 alias 归一后的 canonical id。只认 canonical 不够——第一条 notice 自己
        // 就可能是本地 `turn_xxx`（服务端 id 还没回填），它身上没有 client_turn_id
        // 时 alias map 无法把它和 `msg_xxx` 并到一起，于是第二条照样叠上来。
        const sameTurn = (candidateTurnId: string | undefined, candidateClientTurnId: unknown) => (
          Boolean(candidateTurnId)
          && (
            candidateTurnId === traceTurnId
            || (Boolean(clientTurnId) && candidateTurnId === clientTurnId)
            || (
              typeof candidateClientTurnId === 'string'
              && Boolean(candidateClientTurnId)
              && (candidateClientTurnId === traceTurnId || candidateClientTurnId === clientTurnId)
            )
          )
        );
        const duplicate = slot.realtimeMessages.some((messageItem) => (
          messageItem.role === 'assistant'
          && Boolean(messageItem.metadata?.dispatch_notice)
          && (
            sameTurn(messageItem.turnId, messageItem.metadata?.client_turn_id)
            || canonicalMessageTurnId(messageItem, dupAliasMap) === canonicalTraceTurnId
          )
        )) || slot.serverMessages.some((messageItem) => (
          messageItem.role === 'assistant'
          && Boolean(messageItem.metadata?.dispatch_notice)
          && (
            sameTurn(messageItem.turnId, messageItem.metadata?.client_turn_id)
            || canonicalMessageTurnId(messageItem, dupAliasMap) === canonicalTraceTurnId
          )
        ));
        if (!duplicate) {
          appendRealtime(eventSessionId, {
            id: `notice_${canonicalTraceTurnId || traceTurnId}`,
            turnId: traceTurnId,
            role: 'assistant',
            content: `已转交给 ${memberName}`,
            created_at: new Date().toISOString(),
            metadata: {
              // 把 client_turn_id 一并存下：后续 alias 归一靠它把
              // 本地 `turn_xxx` 与服务端 `msg_xxx` 认成同一轮，
              // 否则下一次 notice 回放会重复追加（真实踩过 7 秒两条）。
              client_turn_id: clientTurnId || traceTurnId,
              dispatch_notice: {
                member_agent_id: item.data.member_agent_id,
                member_name: memberName,
                intent: item.data.intent,
                confidence: item.data.confidence,
              },
            },
          });
        }
      }
      return;
    }
    if (item.event === 'dispatch_failed') {
      upsertVisibleTraceLine({
        id: 'dispatch_failed',
        kind: 'decision',
        text: '转交后未能拿到答案',
        detail: typeof item.data.error_type === 'string' ? item.data.error_type : undefined,
        state: 'failed',
        icon: 'judge',
      });
      return;
    }
    if (item.event === 'step_result') {
      upsertVisibleTraceLine(stepResultTraceLine(item.data));
      return;
    }
    if (
      item.event === 'task_frame_started'
      || item.event === 'task_frame_finished'
      || item.event === 'harness_action_created'
      || item.event === 'harness_action_model_retry'
      || item.event === 'harness_mcp_app_view'
      || item.event === 'harness_tool_completed'
      || item.event === 'harness_step_timeout'
    ) {
      const line = harnessEventTraceLine(item.event, item.data);
      if (line) upsertVisibleTraceLine(line);
      return;
    }
    if (item.event === 'skill_state') {
      const skills = Array.isArray(item.data.currentSkills) ? item.data.currentSkills : [];
      skills
        .map((entry) => normalizeTraceSkill(entry))
        .filter((entry): entry is NonNullable<typeof entry> => Boolean(entry))
        .forEach((skill, index) => {
          const label = streamSkillLabel(item.data, skill);
          const stateKey = skill.stepId || String(index);
          upsertVisibleTraceLine({
            id: `skill_state_${skill.skillId}_${skill.state || 'active'}_${stateKey}`,
            kind: 'skill',
            text: `${label} ${skill.name || skill.skillId}`,
            detail: skill.stepId ? `当前步骤 ${skill.stepId}` : undefined,
            state: skill.state === 'suspended' ? 'completed' : 'running',
            icon: 'advance',
          });
        });
      return;
    }
    if (item.event === 'general_skill_state') {
      const skillName = typeof item.data.skillName === 'string' ? item.data.skillName : '';
      const skillSlug = typeof item.data.skillSlug === 'string' ? item.data.skillSlug : '';
      upsertVisibleTraceLine({
        id: `general_skill_${skillSlug || skillName || 'selected'}`,
        kind: 'skill',
        text: `选择通用技能 ${skillName || skillSlug || ''}`.trim(),
        detail: skillSlug || undefined,
        state: 'running',
        icon: 'advance',
      });
      return;
    }
    if (item.event === 'general_skill_trace') {
      const phase = typeof item.data.phase === 'string' ? item.data.phase : 'trace';
      if (HIDDEN_GENERAL_SKILL_TRACE_PHASES.has(phase)) {
        notifyStream();
        return;
      }
      const text = typeof item.data.message === 'string' ? item.data.message : '执行通用技能';
      const code = typeof item.data.code === 'string' ? item.data.code : '';
      const runtime = typeof item.data.runtime === 'string' ? item.data.runtime : '';
      const attempt = typeof item.data.attempt === 'number' || typeof item.data.attempt === 'string'
        ? String(item.data.attempt)
        : '';
      const trace = getTurnTrace(traceTurnId);
      const sequence = trace.lines.length;
      const isOutputChunk = phase === 'stdout_chunk' || phase === 'stderr_chunk';
      const isStatePhase = GENERAL_SKILL_STATE_PHASES.has(phase);
      // 状态类阶段（如 instructions_loaded）用固定 id 收敛成一行：模型重复
      // read 同一技能会连发多条，逐条新建会把轨迹刷成「已加载技能说明 × N」。
      const id = isOutputChunk
        ? `general_skill_trace_${phase}_${attempt || 'current'}`
        : isStatePhase
          ? `general_skill_trace_state_${phase}`
          : `general_skill_trace_${phase}_${attempt || sequence}`;
      const rawDetail = generalSkillTraceDetail(item.data, phase);
      const existing = trace.lines.find((line) => line.id === id);
      const previousOutput = existing?.output || existing?.detail || '';
      const detail = isOutputChunk && previousOutput && rawDetail ? `${previousOutput}${rawDetail}` : rawDetail;
      const outputInfo = generalSkillTraceOutput(item.data, phase, detail);
      // 状态类阶段被合并时，用重复次数替代「已加载技能说明」的逐条堆叠：
      // 次数本身就是有效信息（说明模型在反复重读同一技能），但只占一行。
      if (isStatePhase && existing) {
        const repeatCount = Number(existing.repeat_count || 1) + 1;
        upsertVisibleTraceLine({
          ...existing,
          id,
          text: `${text}（第 ${repeatCount} 次）`,
          repeat_count: repeatCount,
        });
        return;
      }
      const codePhases = new Set(['plan_created', 'plan_failed', 'attempt_started', 'running_code', 'stdout_chunk', 'stderr_chunk', 'code_finished', 'code_timeout']);
      const runningPhases = new Set(['planning', 'repair_planning', 'attempt_started', 'running_code', 'reflection_reviewing', 'replying']);
      upsertVisibleTraceLine({
        id,
        kind: codePhases.has(phase) ? 'code' : 'decision',
        text,
        detail: outputInfo.output ? undefined : detail,
        code: code || undefined,
        language: code ? (runtime === 'bash' ? 'bash' : 'python') : undefined,
        output: outputInfo.output,
        outputLanguage: outputInfo.language,
        outputTitle: outputInfo.title,
        state: runningPhases.has(phase) ? 'running' : phase.includes('failed') || phase === 'code_timeout' ? 'failed' : 'completed',
        collapsible: Boolean(code || outputInfo.output),
        icon: codePhases.has(phase)
          ? 'generated'
          : phase.startsWith('reflection_') || phase === 'repair_planning'
            ? 'loading'
            : 'advance',
      });
      return;
    }
    if (item.event === 'knowledge_result') {
      upsertVisibleTraceLine({
        id: knowledgeTraceLineId(item.data),
        kind: 'knowledge',
        text: '读取知识库',
        detail: knowledgeResultTraceDetail(item.data),
        state: 'completed',
        icon: 'advance',
      });
      return;
    }
    if (item.event === 'tool_result') {
      const tool = normalizeTraceTool(item.data);
      if (tool) {
        const output = formatTracePayload(tool.content);
        upsertVisibleTraceLine({
          id: `tool_${tool.toolCallId || tool.rawToolName || tool.toolId}`,
          kind: 'tool',
          text: `${tool.isError ? '工具调用失败' : '调用工具'} ${tool.toolName}`,
          detail: toolTraceDetail(tool),
          output: output || undefined,
          outputLanguage: output ? 'json' : undefined,
          outputTitle: output ? '查看工具结果' : undefined,
          state: tool.isError ? 'failed' : 'completed',
          icon: 'tool',
        });
      }
      return;
    }
    if (item.event === 'agent_loop_continued' || item.event === 'agent_loop_completed') {
      const iteration = typeof item.data.iteration === 'number' || typeof item.data.iteration === 'string' ? String(item.data.iteration) : '1';
      const targetTool = typeof item.data.target_tool_name === 'string' ? item.data.target_tool_name : '';
      upsertVisibleTraceLine({
        id: `decision_stepping_tool_continuation_${iteration}`,
        kind: 'decision',
        text: '重新分析',
        detail: item.event === 'agent_loop_continued'
          ? (targetTool ? `决定继续调用 ${targetTool}` : '决定继续调用工具')
          : '判断无需继续调用工具',
        state: 'completed',
        icon: 'loading',
      });
      return;
    }
    if (item.event === 'reflection_decision') {
      const needsRetry = item.data.needs_retry === true;
      const skipped = item.data.skipped === true;
      upsertVisibleTraceLine({
        id: 'reflection',
        kind: 'decision',
        text: skipped ? '反思已关闭' : needsRetry ? '反思后继续尝试' : '反思通过',
        detail: reflectionTraceDetail(item.data),
        state: 'completed',
        icon: 'loading',
      });
      return;
    }
    if (item.event === 'status') {
      if (shouldTouchStream && traceTurnId && eventStream.turnId !== traceTurnId) {
        eventStream.turnId = traceTurnId;
      }
      const phase = typeof item.data.phase === 'string' ? item.data.phase : 'thinking';
      if (phase === 'responding') {
        notifyStream();
        return;
      }
      if (shouldTouchStream) {
        eventStream.phase = publicStreamPhase(item.data);
      }
      const scheduledTaskLine = scheduledTaskStatusTraceLine(phase, item.data);
      if (scheduledTaskLine) {
        upsertVisibleTraceLine(scheduledTaskLine);
      } else if (phase === 'error') {
        upsertVisibleTraceLine(streamErrorTraceLine(item.data, 'error_occurred'));
        finishTrace(traceTurnId, true);
      } else if (phase === 'tool' && typeof item.data.tool_name === 'string') {
        const toolCallId = typeof item.data.tool_call_id === 'string' ? item.data.tool_call_id : item.data.tool_name;
        upsertVisibleTraceLine({ id: `tool_${toolCallId}`, kind: 'tool', text: `正在调用 ${item.data.tool_name}`, state: 'running', icon: 'tool' });
      } else if (phase === 'routing') {
        upsertVisibleTraceLine({ id: 'decision_router', kind: 'decision', text: '判断意图', state: 'running', icon: 'judge' });
      } else if (phase === 'dispatched') {
        // 调度入口：路由已完成、子 turn 已启动。显示「已转交 某同事」而不是
        // 笼统的「正在思考」，用户才知道后面这段等待是谁在处理。
        const memberName = typeof item.data.member_name === 'string'
          ? item.data.member_name
          : '';
        upsertVisibleTraceLine({
          id: 'dispatch_handoff',
          kind: 'decision',
          text: memberName ? `已转交 ${memberName}` : '已转交对应同事',
          detail: typeof item.data.intent === 'string' && item.data.intent
            ? item.data.intent
            : undefined,
          state: 'running',
          icon: 'judge',
        });
      } else if (phase === 'faq') {
        // 「先查 FAQ 再查知识库」要有痕迹：用户加了 FAQ 没命中时，这一行是唯一
        // 能区分「没查」和「查了没命中」的证据。
        const faqQuery = typeof item.data.query === 'string' ? item.data.query.trim() : '';
        const faqHit = item.data.faq_hit === true;
        const faqKeywords = Array.isArray(item.data.faq_keywords)
          ? item.data.faq_keywords.filter((kw): kw is string => typeof kw === 'string')
          : [];
        const faqCandidates = typeof item.data.faq_candidates === 'number' ? item.data.faq_candidates : 0;
        upsertVisibleTraceLine({
          id: `faq_lookup_${faqQuery || 'query'}`,
          kind: 'knowledge',
          text: (typeof item.data.text === 'string' && item.data.text) || (faqHit ? '命中 FAQ' : '检索 FAQ'),
          detail: faqHit && faqKeywords.length
            ? `命中关键词：${faqKeywords.join('、')}`
            : faqCandidates > 0
              ? `候选 ${faqCandidates} 条`
              : undefined,
          state: 'completed',
          icon: 'advance',
        });
      } else if (isKnowledgeTracePhase(phase)) {
        upsertVisibleTraceLine({
          id: knowledgeTraceLineId(item.data),
          kind: 'knowledge',
          text: knowledgeTraceText(item.data),
          detail: knowledgeTraceDetail(item.data),
          state: phase === 'evidence_pack' || phase.startsWith('no_') || phase === 'okf_only' ? 'completed' : 'running',
          icon: 'advance',
        });
      } else if (phase === 'stepping') {
        const repairReason = typeof item.data.repair_reason === 'string' ? item.data.repair_reason : 'main';
        const iteration = typeof item.data.iteration === 'number' || typeof item.data.iteration === 'string' ? `_${item.data.iteration}` : '';
        upsertVisibleTraceLine({
          id: `decision_stepping_${repairReason}${iteration}`,
          kind: 'decision',
          text: repairReason === 'main' ? '决定下一步' : '重新分析',
          state: 'running',
          icon: repairReason === 'main' ? 'advance' : 'loading',
        });
      } else if (phase === 'reflecting') {
        upsertVisibleTraceLine({ id: 'reflection', kind: 'decision', text: '正在反思', state: 'running', icon: 'loading' });
      } else if (phase !== 'received') {
        upsertVisibleTraceLine({
          id: `decision_status_${phase}`,
          kind: 'decision',
          text: shouldTouchStream ? eventStream.phase : publicStreamPhase(item.data),
          state: 'running',
          icon: 'advance',
        });
      }
      notifyStream();
      return;
    }
    if (item.event === 'stream_replace') {
      if (!shouldTouchStream) return;
      const next = typeof item.data.content === 'string' ? item.data.content : '';
      if (eventStream.timer) {
        window.clearTimeout(eventStream.timer);
        eventStream.timer = null;
      }
      eventStream.accumulated = next;
      updateStreaming(eventSessionId, next, getStreamSlot(eventSessionId).turnId || traceTurnId);
      notifyStream();
      return;
    }
    if (item.event === 'stream_delta' || item.event === 'token') {
      if (!shouldTouchStream) return;
      const piece = typeof item.data.content === 'string' ? item.data.content : '';
      if (!piece) return;
      const previous = eventStream.accumulated;
      let next = previous + piece;
      if (previous) {
        if (piece === previous) return;
        if (piece.startsWith(previous)) {
          next = piece;
        }
      }
      if (next === previous) return;
      const hadVisibleText = Boolean(normalizeMessageText(previous));
      eventStream.accumulated = next;
      if (!normalizeMessageText(next)) return;
      if (!hadVisibleText) {
        updateStreaming(eventSessionId, eventStream.accumulated, eventStream.turnId || traceTurnId);
        notifyStream();
        return;
      }
      if (!eventStream.timer) {
        eventStream.timer = window.setTimeout(() => {
          eventStream.timer = null;
          updateStreaming(eventSessionId, eventStream.accumulated, eventStream.turnId || traceTurnId);
        }, 100);
      }
      return;
    }
    if (item.event === 'stream_end') {
      finishTrace(traceTurnId);
      if (!shouldTouchStream) {
        syncTurnUntilAssistant(eventSessionId, traceTurnId);
        notifyTrace();
        return;
      }
      const hadStreamContent = Boolean(normalizeMessageText(eventStream.accumulated));
      finalizeStreaming(eventSessionId);
      if (!hadStreamContent && !hasAssistantMessageForTurn(getSlot(eventSessionId), traceTurnId)) {
        upsertTraceStatusPlaceholder(getSlot(eventSessionId), eventSessionId, traceTurnId);
        notifyStore();
      }
      eventStream.loading = false;
      eventStream.phase = '';
      eventStream.abortController = null;
      eventStream.relayRecoveryStartedAt = null;
      eventStream.relayRecoveryTurnId = null;
      setRunningTurn((current) => (
        current?.sessionId === eventSessionId && current.turnId === traceTurnId ? null : current
      ));
      notifyStream();
      loadSessions();
      window.setTimeout(() => {
        loadMessages(eventSessionId);
        loadTraces(eventSessionId);
        syncTurnUntilAssistant(eventSessionId, traceTurnId);
      }, 250);
      return;
    }
    if (item.event === 'stream_cancelled') {
      const cancelledStreamTurnId = eventStream.turnId || traceTurnId;
      finishTrace(traceTurnId);
      if (!shouldTouchStream) {
        window.setTimeout(() => {
          loadMessages(eventSessionId);
          loadTraces(eventSessionId);
          syncTurnUntilAssistant(eventSessionId, traceTurnId);
        }, 120);
        notifyStream();
        return;
      }
      clearStreamSlot(eventSessionId, false);
      eventStream.relayRecoveryStartedAt = null;
      eventStream.relayRecoveryTurnId = null;
      upsertTraceStatusPlaceholder(getSlot(eventSessionId), eventSessionId, traceTurnId);
      notifyStore();
      window.setTimeout(() => {
        loadMessages(eventSessionId);
        loadTraces(eventSessionId);
        syncTurnUntilAssistant(eventSessionId, traceTurnId);
      }, 120);
      setRunningTurn((current) => (
        current?.sessionId === eventSessionId && (current.turnId === traceTurnId || current.turnId === cancelledStreamTurnId)
          ? null
          : current
      ));
      notifyStream();
      return;
    }
    if (item.event === 'stream_interrupted' || item.event === 'error_occurred') {
      const interruptedStreamTurnId = eventStream.turnId || traceTurnId;
      if (isMissingModelConfigurationError(item.data)) {
        invalidateModelSelection(selectedModelConfigId);
      }
      finishTrace(traceTurnId, true);
      if (!shouldTouchStream) {
        window.setTimeout(() => {
          loadMessages(eventSessionId);
          loadTraces(eventSessionId);
          syncTurnUntilAssistant(eventSessionId, traceTurnId);
        }, 120);
        notifyStream();
        return;
      }
      clearStreamSlot(eventSessionId, true);
      eventStream.relayRecoveryStartedAt = null;
      eventStream.relayRecoveryTurnId = null;
      upsertVisibleTraceLine(streamErrorTraceLine(item.data, item.event));
      window.setTimeout(() => {
        loadMessages(eventSessionId);
        loadTraces(eventSessionId);
        syncTurnUntilAssistant(eventSessionId, traceTurnId);
      }, 120);
      setRunningTurn((current) => (
        current?.sessionId === eventSessionId && (current.turnId === traceTurnId || current.turnId === interruptedStreamTurnId)
          ? null
          : current
      ));
      notifyStream();
      return;
    }
    if (item.event === 'complete' || item.event === 'done') {
      if (!shouldTouchStream) {
        finishTrace(traceTurnId);
        notifyStream();
        return;
      }
      const result = item.data as unknown as ChatTurnResponse;
      const userIntent = typeof result.router_decision?.user_intent === 'string' ? result.router_decision.user_intent : '';
      const decisionReason = typeof result.router_decision?.reason === 'string' ? result.router_decision.reason : '';
      if (userIntent || decisionReason) {
        upsertVisibleTraceLine({
          id: 'decision_router',
          kind: 'decision',
          text: userIntent ? `判断意图 ${userIntent}` : '完成SOP判断',
          detail: decisionReason || undefined,
          state: 'completed',
        });
      }
      finishTrace(traceTurnId);
      const hadStreamContent = Boolean(normalizeMessageText(eventStream.accumulated));
      finalizeStreaming(eventSessionId);
      if (!hadStreamContent && !hasAssistantMessageForTurn(getSlot(eventSessionId), traceTurnId)) {
        upsertTraceStatusPlaceholder(getSlot(eventSessionId), eventSessionId, traceTurnId);
        notifyStore();
      }
      setLastTurn(result);
      eventStream.loading = false;
      eventStream.phase = '';
      eventStream.abortController = null;
      eventStream.relayRecoveryStartedAt = null;
      eventStream.relayRecoveryTurnId = null;
      setRunningTurn((current) => (
        current?.sessionId === eventSessionId && current.turnId === traceTurnId ? null : current
      ));
      notifyStream();
      loadSessions();
      void refreshFreeQuota();
      window.setTimeout(() => {
        loadMessages(eventSessionId);
        loadTraces(eventSessionId);
        syncTurnUntilAssistant(eventSessionId, traceTurnId);
      }, 250);
    }
    if (item.event === 'error') {
      if (isMissingModelConfigurationError(item.data)) {
        invalidateModelSelection(selectedModelConfigId);
      }
      if (!shouldTouchStream) {
        finishTrace(traceTurnId, true);
        notifyStream();
        return;
      }
      eventStream.loading = false;
      eventStream.phase = '';
      eventStream.abortController = null;
      eventStream.relayRecoveryStartedAt = null;
      eventStream.relayRecoveryTurnId = null;
      setRunningTurn((current) => (
        current?.sessionId === eventSessionId && current.turnId === (eventStream.turnId || traceTurnId) ? null : current
      ));
      const errorTurnId = eventStream.turnId || traceTurnId;
      upsertTraceLine(errorTurnId, streamErrorTraceLine(item.data, item.event));
      finishTrace(errorTurnId, true);
      appendRealtime(eventSessionId, {
        id: `scheduled_error_${Date.now()}`,
        turnId: errorTurnId,
        role: 'assistant',
        content: typeof item.data.message === 'string' ? item.data.message : '定时任务执行失败。',
        created_at: new Date().toISOString(),
        isError: true,
      });
      notifyStream();
    }
  }, [
    appendRealtime,
    applySessionTitleSummary,
    clearStreamSlot,
    finalizeStreaming,
    finishTrace,
    getSlot,
    getStreamSlot,
    invalidateModelSelection,
    getTurnTrace,
    loadMessages,
    loadSessions,
    loadTraces,
    notifyStore,
    notifyStream,
    refreshFreeQuota,
    selectedModelConfigId,
    notifyTrace,
    ensureStreamingTraceMessage,
    syncTurnUntilAssistant,
    updateStreaming,
    upsertTraceLine,
  ]);

  const eventTextPayload = useCallback((event: ChatSessionEventRead): string => {
    const data = event.data || {};
    if (typeof data.content === 'string') return data.content;
    if (typeof data.text === 'string') return data.text;
    return '';
  }, []);

  const isTerminalEvent = useCallback((event: ChatSessionEventRead) => (
    event.event === 'complete'
    || event.event === 'done'
    || event.event === 'stream_end'
    || event.event === 'stream_cancelled'
    || event.event === 'stream_interrupted'
    || event.event === 'error_occurred'
    || event.event === 'error'
  ), []);

  const eventTime = useCallback((event: ChatSessionEventRead) => parseMessageTime(event.created_at) || 0, []);

  const hydrateRunningSessionFromEvents = useCallback((id: string, events: ChatSessionEventRead[]) => {
    if (locallyCancelledSessionIdsRef.current.has(id)) return false;
    const traceEvents = events.filter((event) => Boolean(eventTraceTurnId(event)));
    if (!traceEvents.length) return false;
    const slot = getSlot(id);
    if (slot.serverMessages.length === 0) return false;
    const stream = getStreamSlot(id);
    if (stream.loading && stream.abortController) return false;

    const groups = new Map<string, ChatSessionEventRead[]>();
    traceEvents.forEach((event) => {
      const eventTurnId = eventTraceTurnId(event);
      if (!eventTurnId) return;
      const key = `${id}:${eventTurnId}`;
      const bucket = groups.get(key) || [];
      bucket.push(event);
      groups.set(key, bucket);
    });

    const runningGroup = [...groups.values()]
      .map((group) => [...group].sort((left, right) => eventTime(left) - eventTime(right)))
      .sort((left, right) => eventTime(right[right.length - 1]) - eventTime(left[left.length - 1]))
      .find((group) => !group.some((event) => isTerminalSessionEvent(event, isTerminalEvent)));

    if (!runningGroup?.length) return false;

    const turnId = eventTraceTurnId(runningGroup[0]);
    if (!turnId) return false;
    const runningUserMessage = slot.serverMessages.find((messageItem) => (
      messageItem.role === 'user'
      && (effectiveMessageTurnId(messageItem) === turnId || messageItem.id === turnId)
    ));
    if (!runningUserMessage) return false;
    const latestRunningEventTime = eventTime(runningGroup[runningGroup.length - 1]);
    if (latestRunningEventTime <= 0 || Date.now() - latestRunningEventTime > RUNNING_EVENT_RECOVERY_WINDOW_MS) {
      clearStreamSlot(id, false);
      return false;
    }
    if (!hasRecoverableEventProgress(runningGroup)) {
      clearStreamSlot(id, false);
      return false;
    }
    if (hasAssistantCarrierForTurn(slot, turnId)) {
      clearStreamSlot(id, false);
      return false;
    }
    // 僵尸轮次：本地无 SSE、服务端事件已静默（如 serve 重启掐断了进行中的轮次），
    // 再等也不会有终止事件。本地注入「响应中断」收尾，避免触发 1.5s 的
    // messages+trace 轮询洪水（历史曾空转 10 分钟）。
    if (zombieTurnIdsRef.current.has(turnId)) {
      clearStreamSlot(id, false);
      return false;
    }
    if (Date.now() - latestRunningEventTime > CHAT_ZOMBIE_TURN_SILENCE_MS) {
      zombieTurnIdsRef.current.add(turnId);
      clearStreamSlot(id, true);
      appendRealtime(id, {
        id: `stream_interrupted_${turnId}_${Date.now()}`,
        turnId,
        role: 'assistant',
        content: '本次响应已中断（连接意外断开）。请重新发送消息继续。',
        created_at: new Date().toISOString(),
        isError: true,
      });
      finishTrace(turnId, true);
      notifyStream();
      return false;
    }

    let text = '';
    runningGroup.forEach((event) => {
      const payloadText = eventTextPayload(event);
      if (event.event === 'stream_replace') {
        text = payloadText;
      } else if (event.event === 'stream_delta' || event.event === 'token') {
        text = text && payloadText.startsWith(text) ? payloadText : text + payloadText;
      }
    });

    const streamChanged = (
      stream.turnId !== turnId
      || !stream.loading
      || !stream.phase
      || stream.accumulated !== text
      || stream.relayRecoveryTurnId !== turnId
    );
    stream.turnId = turnId;
    stream.loading = true;
    stream.phase = stream.phase || '执行中';
    stream.accumulated = text;
    stream.relayRecoveryStartedAt = stream.relayRecoveryStartedAt || Date.now();
    stream.relayRecoveryTurnId = turnId;
    if (streamChanged && normalizeMessageText(text)) {
      updateStreaming(id, text, turnId);
    }
    setRunningTurn((current) => (
      current?.sessionId === id && current.turnId === turnId
        ? current
        : { sessionId: id, turnId }
    ));

    const unseenRunningEvents = runningGroup.filter((event) => !scheduledEventIdsRef.current.has(event.id));
    unseenRunningEvents.forEach((event) => {
      scheduledEventIdsRef.current.add(event.id);
      const streamEvent = normalizeSessionEventForStream(event);
      if (streamEvent.event === 'stream_replace' || streamEvent.event === 'stream_delta' || streamEvent.event === 'token') return;
      handleStreamEvent(streamEvent, id, turnId);
    });

    if (streamChanged) notifyStream();
    return streamChanged || unseenRunningEvents.length > 0;
  }, [
    appendRealtime,
    clearStreamSlot,
    eventTextPayload,
    eventTime,
    finishTrace,
    getSlot,
    getStreamSlot,
    handleStreamEvent,
    isTerminalEvent,
    notifyStream,
    updateStreaming,
  ]);

  const pollScheduledSessionEvents = useCallback((id: string) => {
    if (locallyCancelledSessionIdsRef.current.has(id)) return Promise.resolve();
    const inFlight = scheduledEventPollsRef.current.get(id);
    if (inFlight) return inFlight;
    const request = api
      .get<ChatSessionEventRead[]>(`/api/chat/sessions/${id}/events?tenant_id=${tenantId}`)
      .then((events) => {
        // 人工接管回复走独立通道：这些事件没有 turn_id，进不了下面的
        // traceEvents（`eventTraceTurnId()` 返回空串就被整体丢掉），而它们
        // 恰恰是「会话里多了一条消息」的唯一通知。所以先单独扫一遍，发现
        // 没处理过的就把消息列表整份重拉。loadMessages 自己带 600ms 合并
        // 窗口且是幂等覆盖，重复触发不会抖动。
        const handoffEvents = events.filter((event) => HANDOFF_PROJECTION_EVENTS.has(event.event));
        if (handoffEvents.length) {
          const fresh = handoffEvents.filter((event) => !scheduledEventIdsRef.current.has(event.id));
          if (fresh.length) {
            fresh.forEach((event) => scheduledEventIdsRef.current.add(event.id));
            void loadMessages(id);
            void loadTraces(id);
            // 会话列表那行摘要也跟着变（后端写了「最近回复：…」），
            // 不刷的话侧栏还是上一条助手消息。
            void loadSessions();
          }
        }
        const traceEvents = events.filter((event) => Boolean(eventTraceTurnId(event)));
        if (!traceEvents.length) return;
        hydrateRunningSessionFromEvents(id, traceEvents);
        const slot = getSlot(id);
        if (slot.serverMessages.length === 0) return;
        const latestLoadedMessageTime = Math.max(
          0,
          ...slot.serverMessages.map((messageItem) => parseMessageTime(messageItem.created_at)),
        );
        const now = Date.now();
        const stream = getStreamSlot(id);
        const recoveringTurnId = (
          stream.loading && !stream.abortController
            ? (stream.relayRecoveryTurnId || stream.turnId || '')
            : ''
        );
        if (recoveringTurnId) {
          const recoveryEvents = traceEvents
            .filter((event) => eventTraceTurnId(event) === recoveringTurnId)
            .sort((left, right) => eventTime(left) - eventTime(right));
          let recoveredText = '';
          recoveryEvents.forEach((event) => {
            const payloadText = eventTextPayload(event);
            if (event.event === 'stream_replace' || event.event === 'assistant_message_created') {
              recoveredText = payloadText;
            } else if (event.event === 'stream_delta' || event.event === 'token') {
              recoveredText = recoveredText && payloadText.startsWith(recoveredText)
                ? payloadText
                : recoveredText + payloadText;
            }
          });
          if (recoveredText && recoveredText !== stream.accumulated) {
            stream.accumulated = recoveredText;
            updateStreaming(id, recoveredText, recoveringTurnId);
            notifyStream();
          }
          const hasTerminalRecoveryEvent = recoveryEvents.some((event) => isTerminalSessionEvent(event, isTerminalEvent));
          if (
            stream.relayRecoveryStartedAt
            && !hasTerminalRecoveryEvent
            && !hasAssistantMessageForTurn(slot, recoveringTurnId)
            && now - stream.relayRecoveryStartedAt >= CHAT_STREAM_IDLE_TIMEOUT_MS
          ) {
            clearStreamSlot(id, true);
            upsertTraceLine(recoveringTurnId, {
              id: 'stream_relay_timeout',
              kind: 'thinking',
              text: '响应同步超时',
              detail: '前端已从事件日志持续同步，但服务端没有写入完成事件。',
              state: 'failed',
              icon: 'loading',
            });
            finishTrace(recoveringTurnId, true);
            appendRealtime(id, {
              id: `stream_relay_timeout_${recoveringTurnId}_${Date.now()}`,
              turnId: recoveringTurnId,
              role: 'assistant',
              content: '本次响应同步超时，请重试发送。',
              created_at: new Date().toISOString(),
              isError: true,
            });
            setRunningTurn((current) => (
              current?.sessionId === id && current.turnId === recoveringTurnId ? null : current
            ));
            notifyStore();
            notifyStream();
            return;
          }
        }
        const unseenEvents = traceEvents.filter((event) => {
          if (scheduledEventIdsRef.current.has(event.id)) return false;
          const timestamp = eventTime(event);
          return timestamp > 0 && (timestamp >= latestLoadedMessageTime || now - timestamp <= RUNNING_EVENT_RECOVERY_WINDOW_MS);
        });
        if (!unseenEvents.length) return;
        const unseenEventsByTurn = new Map<string, ChatSessionEventRead[]>();
        unseenEvents.forEach((event) => {
          const eventTurnId = eventTraceTurnId(event);
          if (!eventTurnId) return;
          const bucket = unseenEventsByTurn.get(eventTurnId) || [];
          bucket.push(event);
          unseenEventsByTurn.set(eventTurnId, bucket);
        });
        unseenEvents.forEach((event) => {
          const eventTurnId = eventTraceTurnId(event);
          if (!eventTurnId) return;
          const liveSseOwnsTurn = Boolean(stream.abortController && stream.turnId === eventTurnId);
          const terminalEvent = isTerminalSessionEvent(event, isTerminalEvent);
          if (shouldDeferPersistedEventToLiveStream(event.event, liveSseOwnsTurn)) return;
          scheduledEventIdsRef.current.add(event.id);
          const hasFinalAssistant = hasAssistantMessageForTurn(slot, eventTurnId);
          if (event.event === 'assistant_message_created') {
            if (!hasFinalAssistant) {
              void loadMessages(id);
              void loadTraces(id);
              syncTurnUntilAssistant(id, eventTurnId);
            }
            return;
          }
          if (terminalEvent && !hasFinalAssistant) {
            syncTurnUntilAssistant(id, eventTurnId);
          }
          const streamEvent = normalizeSessionEventForStream(event);
          if (recoveringTurnId && eventTurnId === recoveringTurnId && STREAM_TEXT_EVENTS.has(streamEvent.event)) {
            return;
          }
          const turnEvents = unseenEventsByTurn.get(eventTurnId) || [event];
          const hasTurnProgress = hasRecoverableEventProgress(turnEvents);
          if (hasAssistantCarrierForTurn(slot, eventTurnId)) return;
          if (!stream.turnId && !terminalEvent && hasTurnProgress) {
            stream.turnId = eventTurnId;
          }
          if (!stream.loading && !terminalEvent) {
            if (!hasTurnProgress) {
              handleStreamEvent(streamEvent, id, eventTurnId, { preserveExistingStreamTurn: true });
              return;
            }
            stream.loading = true;
            stream.phase = '执行中';
            if (hasRenderableStreamingText(stream.accumulated)) {
              updateStreaming(id, stream.accumulated, eventTurnId);
            }
            notifyStream();
          }
          handleStreamEvent(streamEvent, id, eventTurnId, { preserveExistingStreamTurn: true });
        });
      })
      .catch((error) => {
        if (isAuthError(error)) {
          redirectToLogin();
        }
      })
      .finally(() => {
        if (scheduledEventPollsRef.current.get(id) === request) {
          scheduledEventPollsRef.current.delete(id);
        }
      });
    scheduledEventPollsRef.current.set(id, request);
    return request;
  }, [
    appendRealtime,
    clearStreamSlot,
    eventTextPayload,
    eventTime,
    finishTrace,
    getSlot,
    getStreamSlot,
    handleStreamEvent,
    hydrateRunningSessionFromEvents,
    isTerminalEvent,
    loadMessages,
    loadSessions,
    loadTraces,
    notifyStore,
    notifyStream,
    redirectToLogin,
    syncTurnUntilAssistant,
    tenantId,
    updateStreaming,
    upsertTraceLine,
  ]);

  const uploadComposerFiles = useCallback((files: File[]) => {
    const validFiles = files.filter((file) => file.size > 0);
    if (!validFiles.length) return;
    validFiles.forEach((file) => {
      const uploadKey = `upload_${Date.now()}_${Math.random().toString(16).slice(2)}`;
      const controller = new AbortController();
      uploadControllersRef.current.set(uploadKey, controller);
      setComposerAttachments((current) => [
        ...current,
        pendingComposerAttachment(uploadKey, file),
      ]);
      const replace = (next: ComposerAttachment) => {
        setComposerAttachments((current) =>
          current.map((item) => (item.uploadKey === uploadKey ? next : item)),
        );
      };
      void uploadAttachment({
        tenantId,
        file,
        uploadKey,
        signal: controller.signal,
        onAttachment: replace,
        onError: (message) => {
          setComposerAttachments((current) =>
            current.map((item) => (
              item.uploadKey === uploadKey
                ? { ...item, uploadStatus: 'error', error: message }
                : item
            )),
          );
        },
      }).finally(() => {
        uploadControllersRef.current.delete(uploadKey);
      });
    });
  }, [tenantId]);

  const removeComposerAttachment = useCallback((uploadKey: string) => {
    uploadControllersRef.current.get(uploadKey)?.abort();
    uploadControllersRef.current.delete(uploadKey);
    setComposerAttachments((current) => current.filter((item) => item.uploadKey !== uploadKey));
  }, []);

  const handleComposerFileChange = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(event.target.files || []);
    uploadComposerFiles(files);
    event.target.value = '';
  }, [uploadComposerFiles]);

  const handleComposerDragEnter = useCallback((event: DragEvent<HTMLFormElement>) => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    setComposerDragActive(true);
  }, []);

  const handleComposerDragOver = useCallback((event: DragEvent<HTMLFormElement>) => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    setComposerDragActive(true);
  }, []);

  const handleComposerDragLeave = useCallback((event: DragEvent<HTMLFormElement>) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
      setComposerDragActive(false);
    }
  }, []);

  const handleComposerDrop = useCallback((event: DragEvent<HTMLFormElement>) => {
    const files = Array.from(event.dataTransfer.files || []);
    if (!files.length) return;
    event.preventDefault();
    setComposerDragActive(false);
    uploadComposerFiles(files);
  }, [uploadComposerFiles]);

  // 当前会话是否「活跃」：本地有运行中轮次，或服务端状态仍在 running/executing。
  const currentSessionBusy = useMemo(() => {
    if (runningTurn?.sessionId === sessionId) return true;
    // `handoff` 也算活跃：用户正等着 owner 在待回答里回话，这时候最需要紧跟。
    // 不算进来的话，空闲降频到 30s，人工回复最长要等半分钟才出现 —— 体感跟
    // 「没刷新」没区别。这块开销很小（一个会话的事件列表），换来的是秒级可见。
    return sessions.some((item) => item.id === sessionId
      && (item.status === 'running' || item.status === 'executing' || item.status === 'handoff'));
  }, [runningTurn?.sessionId, sessionId, sessions]);

  useEffect(() => {
    if (!auth || !sessionId || isDraftConversationKey(sessionId) || !documentVisible) return;
    const pollCurrentSessionEvents = () => {
      void pollScheduledSessionEvents(sessionId);
    };
    pollCurrentSessionEvents();
    // 空闲降频：活跃轮次保持 5s，空闲会话放宽到 30s。
    const timer = window.setInterval(
      pollCurrentSessionEvents,
      currentSessionBusy ? STREAM_RELAY_RECOVERY_POLL_INTERVAL_MS : SESSION_EVENTS_IDLE_POLL_INTERVAL_MS,
    );
    return () => window.clearInterval(timer);
  }, [auth, currentSessionBusy, documentVisible, pollScheduledSessionEvents, sessionId]);

  useEffect(() => {
    if (!auth) return;
    const pollBackgroundSessions = () => {
      if (document.hidden) return;
      const ids = new Set<string>();
      const isLiveSseSession = (id: string) => Boolean(streamRef.current.get(id)?.abortController);
      sessions.forEach((session) => {
        const looksRunning = session.status === 'running' || session.status === 'executing';
        const updatedAt = parseMessageTime(session.updated_at);
        const recentlyUpdated = updatedAt > 0 && Date.now() - updatedAt <= RUNNING_EVENT_RECOVERY_WINDOW_MS;
        if (looksRunning && recentlyUpdated && !isLiveSseSession(session.id)) ids.add(session.id);
      });
      streamRef.current.forEach((slot, id) => {
        if (slot.loading && !slot.abortController && !isDraftConversationKey(id)) ids.add(id);
      });
      Array.from(ids).slice(0, 8).forEach((id) => {
        void pollScheduledSessionEvents(id);
      });
    };
    pollBackgroundSessions();
    const timer = window.setInterval(pollBackgroundSessions, STREAM_RELAY_RECOVERY_POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [auth, pollScheduledSessionEvents, sessionId, sessions]);

  // 页面回到前台时立即补刷一次：会话列表 + 当前会话事件，补齐后台暂停期间错过的更新。
  useEffect(() => {
    const handleVisibilityChange = () => {
      const visible = !document.hidden;
      setDocumentVisible(visible);
      if (!visible) return;
      void loadSessions();
      if (sessionId && !isDraftConversationKey(sessionId)) {
        void pollScheduledSessionEvents(sessionId);
      }
    };
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => document.removeEventListener('visibilitychange', handleVisibilityChange);
  }, [loadSessions, pollScheduledSessionEvents, sessionId]);

  const executePreparedTurn = useCallback(async (
    prepared: PreparedChatTurn,
    options: { queued?: boolean } = {},
  ) => {
    const resolvedInteractionMode = prepared.interactionMode;
    const currentConversationId = prepared.conversationId;
    const sessionAgentId = prepared.agentId;
    const userText = prepared.text;
    const outgoingAttachments = prepared.attachments;
    const turnId = prepared.turnId;
    const startedAsDraftConversation = isDraftConversationKey(currentConversationId);
    const stream = getStreamSlot(currentConversationId);
    let liveConversationId = currentConversationId;
    let createdSessionId = '';
    locallyCancelledSessionIdsRef.current.delete(currentConversationId);
    if (options.queued) {
      removeQueuedTurnPreview(prepared);
    }
    stream.accumulated = '';
    stream.cancelledTurnId = null;
    stream.turnId = turnId;
    appendRealtime(currentConversationId, {
      id: `local_${turnId}`,
      turnId,
      role: 'user',
      content: userText,
      metadata: {
        ...(outgoingAttachments.length ? { attachments: outgoingAttachments } : {}),
        ...(resolvedInteractionMode === 'scheduled_task' ? { interaction_mode: 'scheduled_task' } : {}),
        ...(prepared.slotSubmission ? { slot_submission: prepared.slotSubmission } : {}),
        ...(prepared.forcedSceneId ? { forced_scene_id: prepared.forcedSceneId } : {}),
        ...(prepared.webSearch ? { web_search: true } : {}),
      },
      created_at: options.queued ? new Date().toISOString() : prepared.createdAt,
    });
    upsertTraceLine(turnId, { id: 'decision_router', kind: 'decision', text: '判断意图', state: 'running', icon: 'judge', provisional: true });
    setCollapsedTraceIds((current) => current.filter((item) => item !== turnId));
    setExpandedTraceIds((current) => (current.includes(turnId) ? current : [...current, turnId]));
    stream.loading = true;
    stream.phase = '正在思考';
    setRunningTurn({ sessionId: currentConversationId, turnId });
    notifyStream();

    const controller = new AbortController();
    stream.abortController = controller;
    let receivedTerminalEvent = false;
    let streamWatchdog: number | null = null;
    let lastStreamEventAt = Date.now();

    const clearRunningTurn = (targetId = liveConversationId) => {
      setRunningTurn((current) => (
        current?.turnId === turnId && (current.sessionId === targetId || current.sessionId === currentConversationId)
          ? null
          : current
      ));
    };

    const clearStreamWatchdog = () => {
      if (streamWatchdog !== null) {
        window.clearTimeout(streamWatchdog);
        streamWatchdog = null;
      }
    };

    const appendInterruptedResponse = (reason: string) => {
      const activeTurnId = getStreamSlot(liveConversationId).turnId || turnId;
      clearStreamSlot(liveConversationId, true);
      appendRealtime(liveConversationId, {
        id: `stream_interrupted_${activeTurnId}_${Date.now()}`,
        turnId: activeTurnId,
        role: 'assistant',
        content: reason,
        created_at: new Date().toISOString(),
        isError: true,
      });
      finishTrace(activeTurnId, true);
      clearRunningTurn(liveConversationId);
      notifyStream();
      window.setTimeout(() => {
        loadMessages(liveConversationId);
        loadTraces(liveConversationId);
        loadSessions();
      }, 250);
    };

    const checkStreamHealth = () => {
      if (receivedTerminalEvent || controller.signal.aborted) return;
      const activeStream = getStreamSlot(liveConversationId);
      if (
        activeStream.abortController !== controller
        || activeStream.cancelledTurnId === turnId
        || (activeStream.turnId && activeStream.cancelledTurnId === activeStream.turnId)
      ) {
        return;
      }
      if (Date.now() - lastStreamEventAt < CHAT_STREAM_HEARTBEAT_GRACE_MS) {
        streamWatchdog = window.setTimeout(checkStreamHealth, CHAT_STREAM_IDLE_CHECK_INTERVAL_MS);
        return;
      }
      controller.abort();
      beginRelayRecovery();
    };

    const armStreamWatchdog = () => {
      lastStreamEventAt = Date.now();
      clearStreamWatchdog();
      streamWatchdog = window.setTimeout(checkStreamHealth, CHAT_STREAM_IDLE_CHECK_INTERVAL_MS);
    };

    const markStreamTerminal = () => {
      receivedTerminalEvent = true;
      clearStreamWatchdog();
    };

    const promoteDraftConversation = (nextSessionId: string) => {
      if (!startedAsDraftConversation || !nextSessionId || nextSessionId === liveConversationId) return;
      // Keep the active conversation resolvable to the real session until the route
      // param catches up, so the transition frame doesn't fall back to the deleted
      // draft slot and briefly render ChatEmptyState.
      pendingPromotedSessionIdRef.current = nextSessionId;
      const previousId = liveConversationId;
      const draftSlot = storeRef.current.get(previousId);
      if (draftSlot) {
        draftSlot.realtimeMessages = draftSlot.realtimeMessages.map((item) => (
          isStreamingMessageId(item.id, previousId)
            ? { ...item, id: streamingMessageId(nextSessionId, effectiveMessageTurnId(item)) }
            : item
        ));
        storeRef.current.set(nextSessionId, draftSlot);
        storeRef.current.delete(previousId);
      }
      const draftStream = streamRef.current.get(previousId);
      if (draftStream) {
        streamRef.current.set(nextSessionId, draftStream);
        streamRef.current.delete(previousId);
      }
      if (locallyCancelledSessionIdsRef.current.has(previousId)) {
        locallyCancelledSessionIdsRef.current.delete(previousId);
        locallyCancelledSessionIdsRef.current.add(nextSessionId);
      }
      if (queuedTurnsRef.current.some((item) => item.conversationId === previousId)) {
        queuedTurnsRef.current = queuedTurnsRef.current.map((item) => (
          item.conversationId === previousId ? { ...item, conversationId: nextSessionId } : item
        ));
        persistQueuedTurns();
        notifyQueue();
      }
      setScheduledDrafts((prev) => {
        if (!prev[previousId]) return prev;
        const next = { ...prev, [nextSessionId]: prev[previousId] };
        delete next[previousId];
        return next;
      });
      setCreatedScheduledTasks((prev) => {
        const previousKey = `session:${previousId}`;
        if (!prev[previousKey]) return prev;
        const next = { ...prev, [`session:${nextSessionId}`]: prev[previousKey] };
        delete next[previousKey];
        return next;
      });
      const now = new Date().toISOString();
      upsertOptimisticSession({
        id: nextSessionId,
        tenant_id: tenantId,
        user_id: userId,
        agent_id: sessionAgentId,
        status: 'active',
        summary: userText || undefined,
        last_agent_question: userText || undefined,
        updated_at: now,
      });
      liveConversationId = nextSessionId;
      setRunningTurn((current) => (
        current?.sessionId === previousId && current.turnId === turnId ? { sessionId: nextSessionId, turnId } : current
      ));
      notifyStore();
      notifyStream();
      // 分享访客的 URL 必须留在 /share/<token>：跳 /workspace/chat/<id> 会让访客
      // 离开免登录 surface（也无权访问该路由）。分享页只沿内存中的 promoted id 走。
      if (!shareMode) {
        navigate(chatSessionPath(nextSessionId), { replace: true });
      }
      loadSessions();
    };

    function beginRelayRecovery() {
      if (receivedTerminalEvent) return;
      clearStreamWatchdog();
      if (startedAsDraftConversation && createdSessionId) {
        promoteDraftConversation(createdSessionId);
      }
      const targetSessionId = liveConversationId;
      if (!targetSessionId || isDraftConversationKey(targetSessionId)) {
        appendInterruptedResponse('本次响应连接中断，未能确认服务端会话。请重试发送。');
        return;
      }
      const activeStream = getStreamSlot(targetSessionId);
      const activeTurnId = activeStream.turnId || turnId;
      activeStream.abortController = null;
      activeStream.loading = true;
      activeStream.phase = activeStream.phase || '执行中';
      activeStream.turnId = activeTurnId;
      activeStream.relayRecoveryStartedAt = activeStream.relayRecoveryStartedAt || Date.now();
      activeStream.relayRecoveryTurnId = activeTurnId;
      if (normalizeMessageText(activeStream.accumulated)) {
        updateStreaming(targetSessionId, activeStream.accumulated, activeTurnId);
      }
      setRunningTurn((current) => (
        current?.sessionId === targetSessionId && current.turnId === activeTurnId
          ? current
          : { sessionId: targetSessionId, turnId: activeTurnId }
      ));
      notifyStream();
      void pollScheduledSessionEvents(targetSessionId);
    }

    try {
      const requestBody: Record<string, unknown> = {
        tenant_id: tenantId,
        user_id: userId,
        agent_id: sessionAgentId,
        message: userText,
        client_turn_id: turnId,
        attachments: outgoingAttachments,
        channel: 'web',
        interaction_mode: resolvedInteractionMode,
        client_timezone: getClientTimeZone(),
        model_config_id: prepared.modelConfigId,
        // 互联网检索开关：仅在用户打开时携带 true；关闭时不带该字段，
        // 后端 web_search 能力不会进入冻结清单（fail-closed）。
        ...(prepared.webSearch ? { web_search: true } : {}),
      };
      if (prepared.slotSubmission) {
        requestBody.slot_submission = prepared.slotSubmission;
      }
      // 表单提交轮必带：文本「人数：4；天数：5；预算：3000」没有关键词，
      // 后端不靠它就无法把这轮归到场景上（会落回普通对话）。
      // 只在「表单提交」这一路生效，普通输入不带，避免误把一句话塞进场景。
      if (prepared.slotSubmission && prepared.forcedSceneId) {
        requestBody.forced_scene_id = prepared.forcedSceneId;
      }
      if (!startedAsDraftConversation) {
        requestBody.session_id = currentConversationId;
      }
      armStreamWatchdog();
      await streamChatTurn(requestBody, (item) => {
        if (!controller.signal.aborted) {
          armStreamWatchdog();
        }
        if (item.event === 'session_created') {
          createdSessionId = String(item.data.newSessionId || item.data.sessionId || '');
          if (startedAsDraftConversation && createdSessionId) {
            promoteDraftConversation(createdSessionId);
          }
          return;
        }
        const eventSessionId = startedAsDraftConversation
          ? liveConversationId
          : String(item.data.sessionId || liveConversationId);
        const eventStream = getStreamSlot(eventSessionId);
        const traceTurnId = explicitStreamTurnId(item.data, eventStream.turnId || turnId);
        if (
          controller.signal.aborted
          || eventStream.cancelledTurnId === turnId
          || Boolean(traceTurnId && eventStream.cancelledTurnId === traceTurnId)
        ) {
          return;
        }
        if (item.event === 'user_message_received') {
          const serverMessageId = typeof item.data.message_id === 'string' ? item.data.message_id : '';
          bindRealtimeUserToServerMessage(eventSessionId, turnId, serverMessageId);
          return;
        }
        if (item.event === 'complete' || item.event === 'done') {
          markStreamTerminal();
          const result = item.data as unknown as ChatTurnResponse;
          const completedSessionId = result.session_id || createdSessionId || String(item.data.sessionId || '');
          handleStreamEvent(item, String(item.data.sessionId || liveConversationId), turnId);
          if (startedAsDraftConversation && completedSessionId) {
            promoteDraftConversation(completedSessionId);
          }
          return;
        }
        if (
          item.event === 'stream_end'
          || item.event === 'stream_cancelled'
          || item.event === 'stream_interrupted'
          || item.event === 'error_occurred'
        ) {
          markStreamTerminal();
        }
        handleStreamEvent(item, eventSessionId, turnId);
      }, controller.signal);
      clearStreamWatchdog();
      if (!receivedTerminalEvent && !controller.signal.aborted) {
        beginRelayRecovery();
      }
    } catch (error) {
      clearStreamWatchdog();
      if (controller.signal.aborted) {
        return;
      }
      if (isMissingModelConfigurationError(error)) {
        finishTrace(getStreamSlot(liveConversationId).turnId || turnId, true);
        clearStreamSlot(liveConversationId, true);
        clearRunningTurn();
        invalidateModelSelection(prepared.modelConfigId);
        notifyStream();
        return;
      }
      if (isAuthError(error)) {
        finishTrace(getStreamSlot(liveConversationId).turnId || turnId, true);
        clearStreamSlot(liveConversationId, true);
        clearRunningTurn();
        notifyStream();
        redirectToLogin();
        return;
      }
      beginRelayRecovery();
    } finally {
      clearStreamWatchdog();
      if (stream.abortController === controller) {
        stream.abortController = null;
        stream.loading = false;
        stream.phase = '';
        clearRunningTurn();
        notifyStream();
      }
    }
  }, [
    appendRealtime,
    bindRealtimeUserToServerMessage,
    clearStreamSlot,
    finalizeStreaming,
    finishTrace,
    getStreamSlot,
    handleStreamEvent,
    invalidateModelSelection,
    loadMessages,
    loadSessions,
    loadTraces,
    navigate,
    notifyQueue,
    notifyStore,
    notifyStream,
    persistQueuedTurns,
    pollScheduledSessionEvents,
    redirectToLogin,
    removeQueuedTurnPreview,
    tenantId,
    updateStreaming,
    upsertOptimisticSession,
    upsertTraceLine,
    userId,
  ]);

  // textOverride：答案尾部动作按钮（如「转人工」）直接以指定文本发一轮，不用把
  // 文本塞进输入框再触发发送——那样会把用户正在写的草稿冲掉，且 state 更新与
  // 本次调用不同步（setInput 后立刻 send 读到的还是旧值）。
  const send = useCallback(async (interactionMode?: ComposerInteractionMode, textOverride?: string) => {
    const outgoingText = (textOverride ?? input).trim();
    const resolvedInteractionMode = interactionMode || composerIntent || 'normal';
    if (!activeConversationId) return;
    if (resolvedInteractionMode === 'scheduled_task' && !outgoingText) {
      notify.warning('请输入要创建的定时任务内容');
      return;
    }
    if (!outgoingText && readyComposerAttachments.length === 0) return;
    if (uploadingComposerAttachment) {
      notify.warning('文件还在解析中，请稍后发送');
      return;
    }
    if (!ensureModelAvailable()) return;
    const currentConversationId = activeConversationId;
    const pendingHandoff = handoffs.find((handoff) => (
      handoff.session_id === currentConversationId && handoff.status === 'pending'
    ));
    if (pendingHandoff) {
      if (resolvedInteractionMode !== 'normal') {
        notify.warning('待回答会话仅支持发送人工回复');
        return;
      }
      // 人工回复支持图片/附件：走同一个 replyToHandoff（附件随回复一起提交），
      // 不带附件时行为与只在文字框里回复完全一致。
      const reply = outgoingText;
      if (!reply && readyComposerAttachments.length === 0) {
        notify.warning('请输入回复内容或添加附件');
        return;
      }
      if (await replyToHandoff(pendingHandoff, reply, readyComposerAttachments.map(toRequestAttachment))) {
        setInput('');
        setComposerAttachments([]);
        setComposerIntent(null);
      }
      return;
    }
    const activeSession = sessionId ? sessions.find((item) => item.id === sessionId) || null : null;
    // 分享页面路由不携带 sessionId（URL 恒为 /share/<token>）；promoted 后的会话 id
    // 只存在于内存。守卫用三种途径识别「对该会话有发言权」：路由能找到 activeSession、
    // 乐观插入尚未被 loadSessions 确认、或 loadSessions 已确认过该会话存在
    // （knownSessionIdsRef）——最后一种同时覆盖分享 promoted 会话与站内深链场景。
    if (
      !isDraftConversation
      && !activeSession
      && !optimisticSessionIdsRef.current.has(currentConversationId)
      && !knownSessionIdsRef.current.has(currentConversationId)
    ) {
      if (sessionsLoading || handoffsLoading) {
        notify.warning('任务信息还在加载，请稍后再发送');
      } else {
        notify.warning('当前账号不能直接向该会话发送消息，请从待回答列表回复');
      }
      return;
    }
    const sessionAgentId = effectiveAgentId;
    if (!sessionAgentId) {
      notify.warning('该任务没有绑定数字员工，请新建任务后再发送');
      return;
    }
    const prepared: PreparedChatTurn = {
      queueId: `queue_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      conversationId: currentConversationId,
      agentId: sessionAgentId,
      turnId: `turn_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      text: outgoingText,
      attachments: readyComposerAttachments.map(toRequestAttachment),
      interactionMode: resolvedInteractionMode,
      modelConfigId: selectedModelConfig?.id,
      createdAt: new Date().toISOString(),
      webSearch: webSearchEnabled,
    };
    if (textOverride === undefined) setInput('');
    setComposerAttachments([]);
    setComposerIntent(null);
    // webSearchEnabled 刻意**不重置**：开关状态跨轮保持（与 ChatGPT 的
    // Search 开关一致），由用户手动关闭。自动重置会让连续联网检索的用户
    // 每轮都要重新打开。
    const stream = getStreamSlot(currentConversationId);
    const hasQueuedTurnForConversation = queuedTurnsRef.current.some(
      (item) => item.conversationId === currentConversationId,
    );
    const sessionReportsRunning = Boolean(
      activeSession
      && (activeSession.status === 'running' || activeSession.status === 'executing'),
    );
    if (stream.loading || currentSessionRunning || sessionReportsRunning || hasQueuedTurnForConversation) {
      enqueuePreparedTurn(prepared);
      return;
    }
    await executePreparedTurn(prepared);
  }, [
    activeConversationId,
    activeDraftAgentId,
    composerIntent,
    currentSessionRunning,
    displayedAgent?.id,
    enqueuePreparedTurn,
    ensureModelAvailable,
    executePreparedTurn,
    getStreamSlot,
    handoffs,
    handoffsLoading,
    input,
    isDraftConversation,
    readyComposerAttachments,
    replyToHandoff,
    selectedAgentId,
    selectedModelConfig?.id,
    sessionId,
    sessions,
    sessionsLoading,
    uploadingComposerAttachment,
    webSearchEnabled,
  ]);

  /** 答案尾部动作按钮（「转人工」）的入口：按给定文本发一轮，不动输入框草稿。 */
  const sendQuickText = useCallback((text: string) => {
    const next = String(text || '').trim();
    if (!next) return;
    void send(undefined, next);
  }, [send]);

  // A2UI：表单提交复用同一条聊天链路——往会话里落一条**用户消息**，附带
  // ``slot_submission``（结构化取值）。后端拿到它直接写槽、跳过槽位抽取
  // LLM；历史回放、企微/微信等渠道的兼容性都不用另做一套。
  //
  // ## 为什么允许草稿态提交
  //
  // 早期这里有 `if (isDraftConversationKey(...)) return` —— 那时表单只可能
  // 出现在**消息里**，而消息必须先有会话，草稿态自然没有表单。但现在胶囊
  // 点开的表单画在输入区（会话还没建时就要能填），照旧挡掉会让「新开对话
  // → 点胶囊 → 填完点提交 → 毫无反应」。`executePreparedTurn` 本来就支持
  // 从草稿态起第一轮（`startedAsDraftConversation` 分支），直接放行即可。
  //
  // ## 为什么要 `forcedSceneId`
  //
  // 提交文本是「人数：4；天数：5；预算：3000」，没有一个触发关键词。不指定
  // 场景后端必然落回普通对话 —— 用户填的表白填了。
  // ## 正在跑一轮时：**入队**，不是弹个红条让用户等
  //
  // 原先这里是 `notify.warning('当前任务仍在执行，请稍后再提交'); return;` ——
  // 用户点了「开始匹配」，表单填得好好的、值全对，只因为上一轮还在收尾就被
  // 拒了，而且**没有任何东西告诉他什么时候能再点**。用户报的原话就是
  // 「点击开始匹配报错」，附一张黄色警告条截图。
  //
  // 对照 `send()`（打字发送）早就做对了：同一个条件下它走
  // `enqueuePreparedTurn(prepared)` —— 进队列、提示「已加入发送队列」、这一轮
  // 结束后自动执行。两条路径对同一件事给出两种反应，就是「同一个东西在不同
  // 地方行为不一样」的典型。
  //
  // ## 判定条件也必须与 `send()` 一致
  //
  // 原先这里只看 `stream.loading || currentSessionRunning` 两项，比 `send()`
  // 少了两项：
  //   - `sessionReportsRunning`：sessions 列表里该会话还是 running/executing
  //     （后端状态，前端 ref 里可能已经是 false）；
  //   - `hasQueuedTurnForConversation`：这个会话里已经有一条在排队。
  //
  // 少了后一项的后果更隐蔽：用户在表单上连点两次，两条提交都直接执行，
  // 同一份槽位被提交两遍（接口被调两次）。
  const submitSlotForm = useCallback(async (
    form: A2UIForm,
    values: Record<string, unknown>,
    forcedSceneId?: string,
  ) => {
    const currentConversationId = activeConversationId;
    if (Object.keys(values).length === 0) return;
    if (!ensureModelAvailable()) return;
    const sessionAgentId = effectiveAgentId;
    if (!sessionAgentId) {
      notify.warning('该任务没有绑定数字员工，请新建任务后再发送');
      return;
    }
    const prepared: PreparedChatTurn = {
      queueId: `queue_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      conversationId: currentConversationId,
      agentId: sessionAgentId,
      turnId: `turn_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      text: slotSubmissionText(form, values),
      attachments: [],
      interactionMode: 'normal',
      modelConfigId: selectedModelConfig?.id,
      createdAt: new Date().toISOString(),
      slotSubmission: values,
      forcedSceneId: forcedSceneId || undefined,
    };
    const stream = getStreamSlot(currentConversationId);
    const hasQueuedTurnForConversation = queuedTurnsRef.current.some(
      (item) => item.conversationId === currentConversationId,
    );
    // 与 `send()` 同源：从 sessions 列表里找当前会话，看后端报的状态。
    // 不能只看本地 ref —— `stream.loading` 在轮次收尾的那几百毫秒里可能已经
    // 是 false，而后端还没把 session 置回 active，此时提交会与上一轮撞车。
    const activeSessionRow = currentConversationId
      ? sessions.find((item) => item.id === currentConversationId) || null
      : null;
    const sessionReportsRunning = Boolean(
      activeSessionRow
      && (activeSessionRow.status === 'running' || activeSessionRow.status === 'executing'),
    );
    if (stream.loading || currentSessionRunning || sessionReportsRunning || hasQueuedTurnForConversation) {
      enqueuePreparedTurn(prepared);
      return;
    }
    await executePreparedTurn(prepared);
  }, [
    activeConversationId,
    currentSessionRunning,
    effectiveAgentId,
    enqueuePreparedTurn,
    ensureModelAvailable,
    executePreparedTurn,
    getStreamSlot,
    selectedModelConfig?.id,
    sessions,
  ]);

  const drainQueuedTurns = useCallback(() => {
    if (queuedTurnProcessingRef.current) return;
    const nextTurn = queuedTurnsRef.current[0];
    if (!nextTurn) return;
    if (sessionsLoading) return;
    if (modelConfigsLoading || modelConfigsLoadError) return;
    // 免费员工：无自己的模型也能继续排队消息（后端走全局免费模型），不弹配置对话框
    if (!selectedModelConfig && displayedAgent?.free_model_enabled !== true) {
      if (canConfigureModels) setModelSetupOpen(true);
      return;
    }
    const queuedSession = sessions.find((item) => item.id === nextTurn.conversationId);
    if (
      queuedSession
      && (queuedSession.status === 'running' || queuedSession.status === 'executing')
    ) {
      return;
    }
    if (
      !queuedSession
      && !isDraftConversationKey(nextTurn.conversationId)
      && !optimisticSessionIdsRef.current.has(nextTurn.conversationId)
    ) {
      return;
    }
    const stream = getStreamSlot(nextTurn.conversationId);
    if (stream.loading || runningTurn?.sessionId === nextTurn.conversationId) return;
    queuedTurnsRef.current = queuedTurnsRef.current.slice(1);
    persistQueuedTurns();
    notifyQueue();
    queuedTurnProcessingRef.current = true;
    void executePreparedTurn(nextTurn, { queued: true }).finally(() => {
      queuedTurnProcessingRef.current = false;
      notifyQueue();
    });
  }, [
    executePreparedTurn,
    getStreamSlot,
    canConfigureModels,
    displayedAgent,
    modelConfigsLoadError,
    modelConfigsLoading,
    notifyQueue,
    persistQueuedTurns,
    runningTurn,
    selectedModelConfig,
    sessions,
    sessionsLoading,
  ]);

  useEffect(() => {
    void queuedTurnsTick;
    drainQueuedTurns();
  }, [drainQueuedTurns, queuedTurnsTick, streamTick]);

  const handleComposerPaste = useCallback((event: ClipboardEvent<HTMLTextAreaElement>) => {
    const clipboardData = event.clipboardData;
    if (!clipboardData || !clipboardContainsComposerImage(clipboardData)) return;
    event.preventDefault();
    void extractPastedComposerFiles(clipboardData).then((files) => {
      if (files.length) uploadComposerFiles(files);
    });
  }, [uploadComposerFiles]);

  const handleComposerPlusAction = useCallback((action: 'upload' | 'scheduled_task') => {
    setComposerPlusOpen(false);
    if (action === 'upload') {
      fileInputRef.current?.click();
      return;
    }
    // 分享访客不得创建定时任务：菜单项已隐藏，这里再兜一层，
    // 防止其他入口（快捷键/旧缓存 UI）把访客带进定时任务模式。
    if (shareMode) return;
    setComposerIntent('scheduled_task');
  }, [shareMode]);

  const openSession = useCallback((id: string) => {
    navigate(chatSessionPath(id));
  }, [navigate]);

  const openDraftForAgent = useCallback((agentId: string) => {
    if (!agentId) return;
    setSelectedAgentId(agentId);
    persistChatSessionAgentFilter(agentId);
    persistSharedAgentScope(agentId, userId);
    emitAgentScopeChange(agentId);
    navigate(`${CHAT_BASE_PATH}/draft/${encodeURIComponent(agentId)}`);
  }, [navigate, persistChatSessionAgentFilter, userId]);

  const openGallery = useCallback(() => {
    navigate('/workspace/gallery');
  }, [navigate]);

  const changeSessionAgentFilter = useCallback((value: string) => {
    const next = value || 'all';
    persistChatSessionAgentFilter(next);
    if (next !== 'all') {
      setSelectedAgentId(next);
      persistSharedAgentScope(next, userId);
      emitAgentScopeChange(next);
    }
  }, [persistChatSessionAgentFilter, userId]);

  return {
    auth,
    SHOW_DEBUG,
    lastTurn,
    /**
     * 分享页是只读的（`send` 里直接拦下发）。空态的快捷提问卡需要它来置灰：
     * 渲染成可点、点下去什么都不发生，比不显示更糟。
     */
    shareMode,
    // 「知识来源」引用卡片：分享访客不展示（来源指向站内知识库，对外不可见），
    // 超级管理员在租户配置里关掉 show_knowledge_citations 后全租户也不展示。
    hideKnowledgeCitations: knowledgeCitationsHidden({
      shareMode,
      showKnowledgeCitations: uiConfig.show_knowledge_citations,
    }),
    // sessions + agents
    sessionsLoading,
    visibleSidebarSessions,
    agents,
    /** 小队（AgentProfileRead 形态，仅供切换器分组渲染）。 */
    dispatcherAgents,
    sessionId,
    sessionReadTimes,
    sessionAgentFilter,
    setSessionAgentFilter: changeSessionAgentFilter,
    sessionFilterOptions,
    // active state
    activeConversationId,
    /**
     * 这一轮实际归属的员工 id（口径见定义处）。入口胶囊按它取数：
     * 与 `submitSlotForm` / `send` 共用一个值，避免「胶囊是 A 的员工、
     * 消息发给了 B」。
     */
    effectiveAgentId,
    displayedAgent,
    displayedProfile,
    /** 当前登录用户（消息列给用户发言署名用；分享访客为 null）。 */
    authUser: auth?.user ?? null,
    currentSession,
    emptyRoleSummary,
    // 多智能体专用的空状态数据（displayedAgentIsDispatcher 为 false 时不用）
    displayedAgentIsDispatcher,
    displayedDispatcher,
    displayedDispatcherLoaded,
    emptyDispatcherSummary,
    emptyDispatcherStats,
    // messages / trace
    displayedMessages,
    turnTraceRef,
    uiConfig,
    /** 供配置页保存后主动通知对话页重取界面配置（避免必须手动刷新才生效）。 */
    refreshUiConfig,
    expandedTraceIds,
    collapsedTraceIds,
    toggleTrace,
    currentStream,
    runningTurn,
    currentSessionRunning,
    isCurrentStreamingTrace,
    // scheduled
    scheduledDrafts,
    createdScheduledTasks,
    dismissedDraftMessageIds,
    currentScheduledDraft,
    hasVisibleMessageScheduledDraft,
    confirmScheduledTask,
    dismissScheduledTaskDraft,
    // composer
    input,
    setInput,
    slashCommands,
    composerAttachments,
    composerDragActive,
    composerPlusOpen,
    setComposerPlusOpen,
    composerIntent,
    setComposerIntent,
    webSearchEnabled,
    setWebSearchEnabled,
    readyComposerAttachments,
    uploadingComposerAttachment,
    composerActive,
    showComposerAvatar,
    isComposing,
    setIsComposing,
    enabledModelConfigs,
    selectedModelConfig,
    changeModelConfig,
    showModelSetupNotice,
    modelSetupNoticeText,
    freeModelNoticeText,
    tenantId,
    canConfigureModels,
    modelConfigsLoading,
    modelSetupOpen,
    setModelSetupOpen,
    completeModelSetup,
    // refs
    chatMessagesRef,
    fileInputRef,
    // handlers
    handleChatMessagesScroll,
    send,
    sendQuickText,
    submitSlotForm,
    abortStream,
    removeQueuedTurn,
    rateMessage,
    setActiveCitation,
    activeCitation,
    // sidebar
    sidebarCollapsed,
    toggleSidebar,
    openSession,
    refreshAgents: loadAgents,
    openDraftForAgent,
    openGallery,
    openRename,
    requestDelete,
    logout: redirectToLogin,
    openAdmin: () => navigate('/enterprise/dashboard'),
    // rename dialog
    renameSession,
    setRenameSession,
    renameTitle,
    setRenameTitle,
    saveRename,
    savingRename,
    // delete dialog
    pendingDelete,
    setPendingDelete,
    confirmDeleteSession,
    deletingSession,
    // handoff
    handoffs,
    handoffsLoading,
    showHandoffInbox,
    setShowHandoffInbox,
    openHandoffInbox,
    handoffNotificationState,
    enableHandoffNotifications,
    handoffReplies,
    setHandoffReplies,
    handoffAttachments,
    uploadHandoffFiles,
    removeHandoffAttachment,
    submitHandoffReply,
    dismissHandoff,
    // composer actions
    handleComposerFileChange,
    handleComposerDragEnter,
    handleComposerDragOver,
    handleComposerDragLeave,
    handleComposerDrop,
    handleComposerPaste,
    removeComposerAttachment,
    handleComposerPlusAction,
    uploadComposerFiles,
    navigate,
  };
}
