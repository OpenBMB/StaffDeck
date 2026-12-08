import {
  type KeyboardEvent,
  type ReactNode,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react';

import EmployeeAvatar from '@/components/EmployeeAvatar';
import StaffdeckIcon, { type StaffdeckIconName } from '@/components/StaffdeckIcon';
import { employeeDisplayName } from '@/employee';
import { formatClientMonthDayClock } from '@/lib/timezone';
import type { ChatMessage, HarnessWorkspaceArtifact, KnowledgeCitation } from '@/types';

import {
  citationDisplayTitle,
  citationKindLabel,
  citationSectionLabel,
  citationSourceLabel,
  formatTraceDuration,
  harnessWorkspaceArtifacts,
  knowledgeCitations,
  normalizeMessageText,
  pendingTraceLabel,
  traceDetails,
  traceLineAllowed,
} from '../../chatHelpers';
import type { TraceLine, TurnTrace } from '../../chatTypes';
import type { UseChatSession } from '../../useChatSession';
import './chatV2-context.css';

/**
 * 对话端 v2 右栏：工作单 / 依据 / 产物。
 *
 * 数据只从 `chat`（`useChatSession` 的返回值）读取，组件自身**不发任何请求**，
 * 也不改 hook 或旧版组件。窄屏下的抽屉由外壳负责，这里不做固定定位或隐藏，
 * 只保证在给定宽高内可滚动。
 *
 * 集成方式：
 * ```tsx
 * <ChatV2Layout chat={chat} context={<ChatV2ContextRail chat={chat} />} />
 * ```
 * 组件返回的是右栏**内容**（不是右栏容器），由外壳的 `cv2-context` 提供宽度与
 * 窄屏抽屉；若想复用旧版的引用详情弹窗，再传 `onCitationClick={chat.setActiveCitation}`。
 *
 * 审批策略：v2 不包含人工审批卡或审批动作。员工执行到需要继续的节点会自动
 * 继续；只有既有的「待回答」（人工转接）入口会在这里提示，点击也只是打开
 * 既有收件箱，不是审批。
 */

export type ContextRailTab = 'task' | 'evidence' | 'artifact';

const TAB_ORDER: ContextRailTab[] = ['task', 'evidence', 'artifact'];

const TAB_LABEL: Record<ContextRailTab, string> = {
  task: '工作单',
  evidence: '依据',
  artifact: '产物',
};

/** 右栏不把整条执行记录抄一遍：只列最近的若干步。 */
const STEP_LIMIT = 8;

export type ChatV2ContextRailProps = {
  chat: UseChatSession;
  /** 初始 tab；集成方可按场景打开「依据」或「产物」。 */
  initialTab?: ContextRailTab;
  /**
   * 点击引用时的回调。不传时只在本栏内高亮；集成时可传
   * `chat.setActiveCitation` 复用旧版的引用详情弹窗。
   */
  onCitationClick?: (citation: KnowledgeCitation) => void;
  /** 额外的根节点 class，方便外壳按自己的栏位/抽屉样式覆盖。 */
  className?: string;
};

function RailSection({
  title,
  meta,
  children,
}: {
  title: string;
  meta?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="chat-v2-ctx__section">
      <div className="chat-v2-ctx__section-head">
        <h2 className="chat-v2-ctx__section-title">{title}</h2>
        {meta ? <span className="chat-v2-ctx__section-meta">{meta}</span> : null}
      </div>
      {children}
    </section>
  );
}

function RailCard({ children }: { children: ReactNode }) {
  return <div className="chat-v2-ctx__card">{children}</div>;
}

function RailRow({
  label,
  value,
  title,
  block = false,
}: {
  label: string;
  value: ReactNode;
  title?: string;
  block?: boolean;
}) {
  return (
    <div className={block ? 'chat-v2-ctx__kv is-block' : 'chat-v2-ctx__kv'} title={title}>
      <span className="chat-v2-ctx__kv-label">{label}</span>
      <b className="chat-v2-ctx__kv-value">{value}</b>
    </div>
  );
}

function EmptyState({
  icon,
  title,
  description,
}: {
  icon: StaffdeckIconName;
  title: string;
  description: ReactNode;
}) {
  return (
    <div className="chat-v2-ctx__empty" role="status">
      <span className="chat-v2-ctx__empty-icon" aria-hidden="true">
        <StaffdeckIcon name={icon} size={18} />
      </span>
      <strong>{title}</strong>
      <p>{description}</p>
    </div>
  );
}

function StepMark({ state }: { state: TraceLine['state'] }) {
  const className = state === 'failed'
    ? 'chat-v2-ctx__step is-failed'
    : state === 'running'
      ? 'chat-v2-ctx__step is-current'
      : 'chat-v2-ctx__step is-done';
  return (
    <span className={className}>
      <span className="chat-v2-ctx__node" aria-hidden="true">
        {state === 'failed' ? '!' : state === 'running' ? '·' : '✓'}
      </span>
    </span>
  );
}

/** 取最近一条带 trace 的助手消息（与旧版右栏同一口径）。 */
function lastTrace(
  messages: UseChatSession['displayedMessages'],
  store: UseChatSession['turnTraceRef'],
): TurnTrace | null {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const item = messages[i];
    if (item.role !== 'assistant') continue;
    const trace = store.current.get(item.turnId || item.turn_id || item.id);
    if (trace && trace.lines.length > 0) return trace;
  }
  return null;
}

function stepDuration(line: TraceLine): string {
  const ms = line.durationMs
    ?? (line.startedAt && line.completedAt ? line.completedAt - line.startedAt : 0);
  return ms > 0 ? formatTraceDuration(ms) : '';
}

/**
 * 本轮引用：取最后一条带引用的助手消息。
 *
 * 先走 `knowledgeCitations`，让编号与正文上标一致（并复用同文档去重）；
 * 若正文没有 `[n]` 导致 helper 返回空，则退回原始 metadata —— 右栏的职责
 * 是「这一轮读了什么」，不能因为正文没有编号就整块消失。
 */
function latestTurnCitations(messages: ChatMessage[]): KnowledgeCitation[] {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (message.role !== 'assistant') continue;
    const raw = message.metadata?.knowledge_citations;
    if (!Array.isArray(raw) || raw.length === 0) continue;

    const parsed = knowledgeCitations(message, message.content || '');
    if (parsed.length > 0) return parsed;

    return raw
      .filter((citation): citation is KnowledgeCitation => Boolean(citation && citation.id))
      .map((citation, index) => {
        const label = citation.label || `[${index + 1}]`;
        return {
          ...citation,
          label,
          labels: citation.labels?.length ? citation.labels : [label],
        };
      });
  }
  return [];
}

/** 本轮产物：跨消息按 task_frame_id + path 去重，后出现的保持后出现顺序。 */
function collectedArtifacts(messages: ChatMessage[]): HarnessWorkspaceArtifact[] {
  const seen = new Set<string>();
  const result: HarnessWorkspaceArtifact[] = [];
  for (const message of messages) {
    for (const artifact of harnessWorkspaceArtifacts(message)) {
      const key = `${artifact.task_frame_id}\u001f${artifact.path}`;
      if (seen.has(key)) continue;
      seen.add(key);
      result.push(artifact);
    }
  }
  return result;
}

function citationNumber(citation: KnowledgeCitation, fallback: number): string {
  const raw = citation.labels?.[0] || citation.label || '';
  const match = raw.match(/\d+/);
  return match ? match[0] : String(fallback);
}

function citationSourceText(citation: KnowledgeCitation): string {
  if (citation.source_type === 'web' || citation.url) {
    if (citation.site) return citation.site;
    if (citation.url) {
      try {
        return new URL(citation.url).hostname.replace(/^www\./, '');
      } catch {
        return '互联网来源';
      }
    }
    return '互联网来源';
  }
  const sourcePath = citationSourceLabel(citation);
  if (sourcePath) return sourcePath;
  if (citation.section_path) return citationSectionLabel(citation);
  if (citation.concept_id) return `知识图谱 · ${citation.concept_id}`;
  return citation.kind === 'concept' || citation.kind === 'okf' ? '知识图谱' : '企业知识库';
}

function citationSummaryText(citation: KnowledgeCitation): string {
  const firstChunk = citation.mergedChunks?.[0];
  const text = citation.summary
    || citation.excerpt
    || citation.content
    || firstChunk?.summary
    || firstChunk?.excerpt
    || '';
  return normalizeMessageText(text).slice(0, 160);
}

function formatBytes(size?: number | null): string {
  if (typeof size !== 'number' || !Number.isFinite(size) || size <= 0) return '';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(size < 10 * 1024 ? 1 : 0)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

function artifactName(artifact: HarnessWorkspaceArtifact): string {
  const displayName = artifact.display_name?.trim();
  if (displayName) return displayName;
  const segments = artifact.path.split('/').filter(Boolean);
  return segments[segments.length - 1] || artifact.path;
}

function artifactKind(artifact: HarnessWorkspaceArtifact): string {
  const name = artifactName(artifact).toLowerCase();
  const extension = name.includes('.') ? name.split('.').pop() || '' : '';
  const byExtension: Record<string, string> = {
    pdf: 'PDF',
    doc: 'DOC',
    docx: 'DOCX',
    xls: 'XLS',
    xlsx: 'XLSX',
    csv: 'CSV',
    ppt: 'PPT',
    pptx: 'PPTX',
    md: 'MD',
    txt: 'TXT',
    json: 'JSON',
    png: 'IMG',
    jpg: 'IMG',
    jpeg: 'IMG',
    webp: 'IMG',
    svg: 'IMG',
    zip: 'ZIP',
  };
  if (byExtension[extension]) return byExtension[extension];
  const contentType = artifact.content_type?.toLowerCase() || '';
  if (contentType.includes('pdf')) return 'PDF';
  if (contentType.includes('spreadsheet') || contentType.includes('excel')) return 'XLSX';
  if (contentType.includes('word')) return 'DOCX';
  if (contentType.startsWith('image/')) return 'IMG';
  if (contentType.startsWith('text/')) return 'TXT';
  return 'FILE';
}

function shortId(id: string): string {
  if (id.length <= 14) return id;
  return `${id.slice(0, 8)}…${id.slice(-4)}`;
}

function sessionStatusText(status: string | undefined, running: boolean): {
  text: string;
  tone: 'running' | 'waiting' | 'done' | 'idle';
} {
  if (running) return { text: '执行中', tone: 'running' };
  switch (status) {
    case 'running':
    case 'executing':
      return { text: '执行中', tone: 'running' };
    case 'handoff':
      return { text: '等待人工', tone: 'waiting' };
    case 'awaiting_user':
      return { text: '待补充', tone: 'waiting' };
    case 'paused':
      return { text: '已暂停', tone: 'waiting' };
    case 'completed':
    case 'done':
      return { text: '已完成', tone: 'done' };
    case 'failed':
      return { text: '未完成', tone: 'waiting' };
    case 'cancelled':
    case 'canceled':
      return { text: '已取消', tone: 'idle' };
    case 'active':
    case 'idle':
      return { text: '待命', tone: 'idle' };
    default:
      // 不把后端的内部枚举直接抛给用户：未知状态统一用中文兜底。
      return { text: status ? '未知状态' : '待开始', tone: 'idle' };
  }
}

export default function ChatV2ContextRail({
  chat,
  initialTab = 'task',
  onCitationClick,
  className,
}: ChatV2ContextRailProps) {
  const {
    displayedAgent,
    displayedProfile,
    displayedMessages,
    turnTraceRef,
    uiConfig,
    webSearchEnabled,
    currentSession,
    currentSessionRunning,
    activeCitation,
  } = chat;

  const [tab, setTab] = useState<ContextRailTab>(initialTab);
  const [selectedCitationId, setSelectedCitationId] = useState<string | null>(null);
  const idBase = useId();
  const tabRefs = useRef<Partial<Record<ContextRailTab, HTMLButtonElement | null>>>({});

  const trace = useMemo(
    () => lastTrace(displayedMessages, turnTraceRef),
    [displayedMessages, turnTraceRef, currentSessionRunning],
  );

  const allSteps = useMemo(() => {
    if (!trace) return [];
    return traceDetails(trace.lines.filter((line) => traceLineAllowed(line, uiConfig)));
  }, [trace, uiConfig]);

  const steps = allSteps.slice(-STEP_LIMIT);

  const citations = useMemo(
    () => latestTurnCitations(displayedMessages),
    [displayedMessages],
  );

  const artifacts = useMemo(
    () => collectedArtifacts(displayedMessages),
    [displayedMessages],
  );

  const agentName = displayedAgent ? employeeDisplayName(displayedAgent) : '未选择员工';
  const roleName = displayedProfile?.roleName || '数字员工';
  const sessionTitle = currentSession?.title?.trim()
    || (currentSession ? '未命名工作单' : '新工作单');
  const status = sessionStatusText(currentSession?.status, currentSessionRunning);

  const running = Boolean(trace && !trace.completedAt);
  const totalDuration = trace
    ? (trace.durationMs ?? (trace.completedAt ? trace.completedAt - trace.startedAt : 0))
    : 0;

  /**
   * 有执行记录、但明细被租户配置全部过滤掉了。此时不能谎称「没有执行步骤」，
   * 也不能把过滤掉的行画回来 —— 只能说明「执行了，明细已关闭」。
   */
  const stepsFiltered = Boolean(trace) && steps.length === 0;
  const pendingLabel = running && stepsFiltered && trace
    ? pendingTraceLabel(trace.lines)
    : '';

  const traceLines = trace?.lines ?? [];
  const completedSteps = traceLines.filter((line) => line.state === 'completed').length;
  const failedSteps = traceLines.filter((line) => line.state === 'failed').length;
  const artifactsWithSha = artifacts.filter((artifact) => Boolean(artifact.sha256)).length;

  const handoffs = chat.handoffs ?? [];
  const waitingHuman = currentSession?.status === 'handoff' || handoffs.length > 0;
  const hasSession = Boolean(currentSession);

  const updatedAt = formatClientMonthDayClock(
    currentSession?.updated_at
      || displayedMessages[displayedMessages.length - 1]?.created_at,
  );

  const lastVisibleSkill = [...traceLines].reverse().find(
    (line) => line.kind === 'skill' && traceLineAllowed(line, uiConfig),
  );
  const currentStep = lastVisibleSkill?.text
    || currentSession?.active_step_id
    || currentSession?.active_skill_id
    || '';

  const highlightedCitationId = selectedCitationId || activeCitation?.id || null;

  function selectTab(next: ContextRailTab) {
    setTab(next);
  }

  function moveTab(event: KeyboardEvent<HTMLButtonElement>, current: ContextRailTab) {
    const index = TAB_ORDER.indexOf(current);
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % TAB_ORDER.length;
    if (event.key === 'ArrowLeft') nextIndex = (index - 1 + TAB_ORDER.length) % TAB_ORDER.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = TAB_ORDER.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    const next = TAB_ORDER[nextIndex];
    setTab(next);
    tabRefs.current[next]?.focus();
  }

  function openCitation(citation: KnowledgeCitation) {
    setSelectedCitationId(citation.id);
    onCitationClick?.(citation);
  }

  function openHandoffInbox() {
    // 既有能力：打开「待回答」收件箱。没有该方法（分享/嵌入场景的轻量 mock）
    // 时自然退化为纯提示，不伪造一个空动作。
    chat.openHandoffInbox?.();
  }

  const taskPanel = (
    <div className="chat-v2-ctx__panel" role="tabpanel" id={`${idBase}-panel-task`} aria-labelledby={`${idBase}-tab-task`}>
      {!hasSession && displayedMessages.length === 0 ? (
        <EmptyState
          icon="file"
          title="还没有工作单"
          description="选择一位员工并开始对话后，工作单信息、SOP 进度与交接提示会显示在这里。"
        />
      ) : null}

      <RailSection
        title="工作单信息"
        meta={currentSession ? shortId(currentSession.id) : '待创建'}
      >
        {hasSession || displayedMessages.length > 0 ? (
          <RailCard>
            <RailRow label="工作单" value={sessionTitle} title={sessionTitle} />
            {currentSession ? (
              <RailRow label="会话编号" value={shortId(currentSession.id)} title={currentSession.id} />
            ) : null}
            <RailRow label="承接员工" value={agentName} />
            <RailRow label="会话状态" value={status.text} />
            <RailRow label="会话类型" value={currentSession?.is_scheduled ? '定时任务' : '即时对话'} />
            <RailRow
              label="模型"
              value="自动"
            />
            <RailRow label="互联网检索" value={webSearchEnabled ? '已开启' : '已关闭'} />
            {currentStep ? (
              <RailRow label="当前步骤" value={currentStep} title={currentStep} />
            ) : null}
            {updatedAt ? <RailRow label="最近更新" value={updatedAt} /> : null}
            {currentSession?.summary ? (
              <RailRow
                label="摘要"
                value={currentSession.summary}
                title={currentSession.summary}
                block
              />
            ) : null}
          </RailCard>
        ) : (
          <RailCard>
            <RailRow label="工作单" value={sessionTitle} title={sessionTitle} />
            <RailRow label="承接员工" value={agentName} />
            <RailRow label="模型" value="自动" />
          </RailCard>
        )}
      </RailSection>

      <RailSection
        title="SOP 进度"
        meta={trace
          ? (running ? '进行中' : (totalDuration > 0 ? formatTraceDuration(totalDuration) : '已完成'))
          : hasSession
            ? (running ? '进行中' : '未记录')
            : '待开始'}
      >
        {steps.length > 0 ? (
          <RailCard>
            {steps.map((line) => {
              const duration = stepDuration(line);
              return (
                <div
                  className="chat-v2-ctx__step-row"
                  key={line.id}
                  title={line.detail || line.text}
                >
                  <StepMark state={line.state} />
                  <span className="chat-v2-ctx__step-text">{line.text}</span>
                  <span className="chat-v2-ctx__step-time">
                    {line.state === 'failed'
                      ? '失败'
                      : line.state === 'running'
                        ? (duration || '进行中')
                        : (duration || '完成')}
                  </span>
                </div>
              );
            })}
          </RailCard>
        ) : (
          <RailCard>
            <div className="chat-v2-ctx__empty is-inline" role="status">
              {pendingLabel ? (
                <p>{pendingLabel}…</p>
              ) : stepsFiltered ? (
                <>
                  <p>本轮已执行，耗时 {totalDuration > 0 ? formatTraceDuration(totalDuration) : '—'}。</p>
                  <p className="chat-v2-ctx__muted">调用明细已在「界面配置」里关闭，开启后可查看每一步。</p>
                </>
              ) : hasSession && !running ? (
                <>
                  <p>本轮已结束，没有留下执行步骤。</p>
                  <p className="chat-v2-ctx__muted">可能是历史会话，或「界面配置」关闭了轨迹展示。</p>
                </>
              ) : (
                <>
                  <p>本轮还没有执行步骤。</p>
                  <p className="chat-v2-ctx__muted">员工开始执行后，SOP 进度会显示在这里。</p>
                </>
              )}
            </div>
          </RailCard>
        )}
        {allSteps.length > steps.length ? (
          <p className="chat-v2-ctx__note">仅显示最近 {STEP_LIMIT} 步，完整记录可在对话里查看执行详情。</p>
        ) : null}
      </RailSection>

      <RailSection title="交接与接管" meta={waitingHuman ? '需要人工' : '自动继续'}>
        <div className={waitingHuman ? 'chat-v2-ctx__takeover is-waiting' : 'chat-v2-ctx__takeover'}>
          <strong>
            {waitingHuman
              ? '员工已暂停，等待人工同事回复'
              : running
                ? '员工会自动继续'
                : hasSession
                  ? '本轮已结束'
                  : '开始对话后自动推进'}
          </strong>
          <p>
            {waitingHuman
              ? '回复后员工会自动接着处理，不需要额外确认。'
              : running
                ? '执行到需要继续的节点会自动继续，不会停下来等确认；需要人工同事协助时会进入待回答。'
                : hasSession
                  ? '如果结果有偏差，直接在对话里补充要求即可，员工会接着处理。'
                  : '员工执行时的工作单、SOP 与依据都会留在本栏，便于随时回看。'}
          </p>
          {waitingHuman && handoffs.length > 0 ? (
            <button type="button" className="chat-v2-ctx__takeover-action" onClick={openHandoffInbox}>
              查看待回答（{handoffs.length}）
            </button>
          ) : null}
        </div>
      </RailSection>
    </div>
  );

  const evidencePanel = (
    <div className="chat-v2-ctx__panel" role="tabpanel" id={`${idBase}-panel-evidence`} aria-labelledby={`${idBase}-tab-evidence`}>
      {citations.length === 0 ? (
        <EmptyState
          icon="database"
          title="这一轮还没有引用来源"
          description="当员工检索知识库或网页时，引用会出现在这里，编号与正文上标一一对应。"
        />
      ) : (
        <>
          <RailSection title="本轮引用" meta={`${citations.length} 个来源`}>
            <RailCard>
              {citations.map((citation, index) => {
                const selected = highlightedCitationId === citation.id;
                const labels = citation.labels?.length
                  ? citation.labels
                  : (citation.label ? [citation.label] : []);
                const summary = citationSummaryText(citation);
                return (
                  <button
                    type="button"
                    key={citation.id}
                    className={selected
                      ? 'chat-v2-ctx__source is-active'
                      : 'chat-v2-ctx__source'}
                    onClick={() => openCitation(citation)}
                    aria-pressed={selected}
                    title={labels.length > 1 ? `引用 ${labels.join(' ')}` : undefined}
                  >
                    <span className="chat-v2-ctx__source-number" aria-hidden="true">
                      {citationNumber(citation, index + 1)}
                    </span>
                    <span className="chat-v2-ctx__source-title">
                      {citationDisplayTitle(citation)}
                    </span>
                    {summary ? <span className="chat-v2-ctx__source-snippet">{summary}</span> : null}
                    <span className="chat-v2-ctx__source-meta">
                      <StaffdeckIcon
                        name={citation.source_type === 'web' || citation.url ? 'globe' : 'file'}
                        size={11}
                      />
                      <span className="chat-v2-ctx__source-origin">{citationSourceText(citation)}</span>
                      <span aria-hidden="true">·</span>
                      <span>
                        {citation.source_type === 'web' || citation.url
                          ? '互联网来源'
                          : citationKindLabel(citation)}
                      </span>
                    </span>
                  </button>
                );
              })}
            </RailCard>
          </RailSection>
          <p className="chat-v2-ctx__note">
            点击来源可查看原文位置；引用编号与正文上标一一对应。
          </p>
        </>
      )}
    </div>
  );

  const artifactPanel = (
    <div className="chat-v2-ctx__panel" role="tabpanel" id={`${idBase}-panel-artifact`} aria-labelledby={`${idBase}-tab-artifact`}>
      <RailSection title="本轮产物" meta={artifacts.length > 0 ? `${artifacts.length} 份` : '暂无'}>
        {artifacts.length === 0 ? (
          <RailCard>
            <div className="chat-v2-ctx__empty is-inline" role="status">
              <p>这一轮还没有产物。</p>
              <p className="chat-v2-ctx__muted">员工生成文件后，会在这里列出。</p>
            </div>
          </RailCard>
        ) : (
          <RailCard>
            {artifacts.map((artifact) => {
              const kind = artifactKind(artifact);
              const displayName = artifactName(artifact);
              const size = formatBytes(artifact.size);
              const showPath = Boolean(artifact.display_name) && artifact.path !== displayName;
              return (
                <div
                  className="chat-v2-ctx__file"
                  key={`${artifact.task_frame_id}\u001f${artifact.path}`}
                  title={artifact.path}
                >
                  <span className={`chat-v2-ctx__file-kind is-${kind.toLowerCase()}`} aria-hidden="true">
                    {kind}
                  </span>
                  <span className="chat-v2-ctx__file-copy">
                    <span className="chat-v2-ctx__file-name">{displayName}</span>
                    {showPath ? <span className="chat-v2-ctx__file-path">{artifact.path}</span> : null}
                    {artifact.description ? (
                      <span className="chat-v2-ctx__file-desc">{artifact.description}</span>
                    ) : null}
                  </span>
                  {size ? <span className="chat-v2-ctx__file-size">{size}</span> : null}
                </div>
              );
            })}
          </RailCard>
        )}
      </RailSection>

      <RailSection title="自检与说明" meta="自动汇总">
        <RailCard>
          <RailRow
            label="执行步骤"
            value={trace
              ? `${completedSteps} 步完成${failedSteps > 0 ? ` · ${failedSteps} 步失败` : ''}`
              : '尚未开始'}
          />
          <RailRow label="产物落盘" value={artifacts.length > 0 ? `${artifacts.length} 份` : '尚未生成'} />
          <RailRow
            label="文件指纹"
            value={artifacts.length > 0
              ? `${artifactsWithSha} / ${artifacts.length} 份已记录`
              : '—'}
            title="记录 sha256 的产物可在下载后校验一致性"
          />
          <RailRow label="引用来源" value={citations.length > 0 ? `${citations.length} 个` : '暂无'} />
        </RailCard>
      </RailSection>

      <p className="chat-v2-ctx__note">
        {failedSteps > 0
          ? '本轮有失败的执行步骤，产物可能不完整；可以直接在对话里让员工重试。'
          : '产物来自员工执行的工作区文件，随工作单保留；关闭会话不会丢失。'}
      </p>
    </div>
  );

  return (
    <div
      className={className ? `chat-v2-ctx ${className}` : 'chat-v2-ctx'}
      role="region"
      aria-label="会话上下文"
      data-testid="chat-v2-context-rail"
    >
      <header className="chat-v2-ctx__head">
        <EmployeeAvatar agent={displayedAgent} size={32} radius={10} />
        <div className="chat-v2-ctx__who">
          <strong>{agentName}</strong>
          <span>{roleName} · {sessionTitle}</span>
        </div>
        <span className={`chat-v2-ctx__status is-${status.tone}`}>
          <i className="chat-v2-ctx__status-dot" aria-hidden="true" />
          {status.text}
        </span>
      </header>

      <div className="chat-v2-ctx__tabs" role="tablist" aria-label="上下文分类">
        {TAB_ORDER.map((key) => {
          const count = key === 'evidence'
            ? citations.length
            : key === 'artifact'
              ? artifacts.length
              : 0;
          const selected = tab === key;
          return (
            <button
              type="button"
              key={key}
              id={`${idBase}-tab-${key}`}
              ref={(node) => {
                tabRefs.current[key] = node;
              }}
              role="tab"
              aria-selected={selected}
              aria-controls={`${idBase}-panel-${key}`}
              tabIndex={selected ? 0 : -1}
              className={selected ? 'chat-v2-ctx__tab is-active' : 'chat-v2-ctx__tab'}
              onClick={() => selectTab(key)}
              onKeyDown={(event) => moveTab(event, key)}
            >
              {TAB_LABEL[key]}
              {count > 0 ? <span className="chat-v2-ctx__count">{count}</span> : null}
            </button>
          );
        })}
      </div>

      <div className="chat-v2-ctx__body">
        {tab === 'task' ? taskPanel : null}
        {tab === 'evidence' ? evidencePanel : null}
        {tab === 'artifact' ? artifactPanel : null}
      </div>
    </div>
  );
}