import { staffdeckDisplayText } from '@/employee';
import { parseBackendDateTime } from '@/lib/timezone';
import type { ChatSession } from '@/types';

/**
 * v2 会话栏的纯函数部分：标题、副标题、时间、按天分组、本地搜索。
 *
 * 为什么在这里重写一遍，而不是复用 `AppSidebar.tsx` 里的同名私有函数？
 * 那些函数没有导出，而本任务的边界明确禁止修改 `src/components/`。复制的是
 * 二十行判空与展示逻辑，语义与旧栏完全一致（含 `parseBackendDateTime` 的
 * naive-UTC 处理，否则东八区会把「今天 06:00」的会话分到「昨天」）。
 * 等 v2 稳定、旧栏下线之后，再把这一份提成公共模块。
 */

const SESSION_GROUP_LABELS = ['今天', '昨天', '近 7 天', '更早'] as const;

export type SessionGroupLabel = (typeof SESSION_GROUP_LABELS)[number];

export type SessionGroup = {
  label: SessionGroupLabel;
  sessions: ChatSession[];
};

/** 会话标题：优先会话标题；历史团队会话清理「团队 xxx · TL 对话」前缀。 */
export function sessionTitle(session: ChatSession): string {
  const raw = session.title ? staffdeckDisplayText(session.title) : session.id || '新对话';
  if (!session.team_id) return raw;
  return staffdeckDisplayText(
    session.team_name || raw.replace(/^团队\s*/, '').replace(/\s*·\s*TL 对话$/, ''),
  );
}

/** 会话副标题：最近一次员工回复/摘要（列表第二行）。没有内容时给一句兜底。 */
export function sessionSubtitle(session: ChatSession): string {
  const recent = (session.last_agent_question || session.summary || '')
    .replace(/^最近回复[:：]\s*/, '');
  return recent ? staffdeckDisplayText(recent) : '新对话 · 还没有回复';
}

/** 列表右侧的时间戳：今天只显示时分，其它显示月/日（设计稿的紧凑两行式）。 */
export function sessionTimeLabel(session: ChatSession, now: Date = new Date()): string {
  const date = parseBackendDateTime(session.updated_at);
  if (Number.isNaN(date.getTime())) return '';
  const sameDay = date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate();
  if (sameDay) {
    const pad = (value: number) => String(value).padStart(2, '0');
    return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }
  return `${date.getMonth() + 1}/${date.getDate()}`;
}

/**
 * 会话按 `updated_at` 落到「今天 / 昨天 / 近 7 天 / 更早」。
 * `parseBackendDateTime` 负责把后端的 naive UTC 字符串按真实时区解读。
 */
export function sessionGroupLabel(updatedAt: string, now: Date = new Date()): SessionGroupLabel {
  const date = parseBackendDateTime(updatedAt);
  if (Number.isNaN(date.getTime())) return '更早';
  const startOf = (value: Date) => new Date(
    value.getFullYear(),
    value.getMonth(),
    value.getDate(),
  ).getTime();
  const diffDays = Math.round((startOf(now) - startOf(date)) / 86_400_000);
  if (diffDays <= 0) return '今天';
  if (diffDays === 1) return '昨天';
  if (diffDays <= 7) return '近 7 天';
  return '更早';
}

/** 按天分组；组的顺序固定，空组不输出。输入顺序（后端按更新倒序）在组内保留。 */
export function groupSessionsByRecency(sessions: readonly ChatSession[]): SessionGroup[] {
  const buckets = new Map<SessionGroupLabel, ChatSession[]>();
  sessions.forEach((session) => {
    const label = sessionGroupLabel(session.updated_at);
    const bucket = buckets.get(label);
    if (bucket) bucket.push(session);
    else buckets.set(label, [session]);
  });
  return SESSION_GROUP_LABELS
    .filter((label) => buckets.has(label))
    .map((label) => ({ label, sessions: buckets.get(label) as ChatSession[] }));
}

/**
 * 本地搜索：标题 + 副标题包含关键词即命中（大小写不敏感，与旧栏一致）。
 * 注意数据源是 `chat.visibleSidebarSessions`，已经按员工筛选过。
 */
export function filterSessions(
  sessions: readonly ChatSession[],
  query: string,
): ChatSession[] {
  const keyword = query.trim().toLowerCase();
  if (!keyword) return [...sessions];
  return sessions.filter((session) => (
    `${sessionTitle(session)} ${sessionSubtitle(session)}`.toLowerCase().includes(keyword)
  ));
}

/** 会话状态点语义：运行中 / 待人工回答 / 有未读回复 / 普通。 */
export type SessionStatusTone = 'running' | 'unread' | 'idle';

export function sessionStatusTone(
  session: ChatSession,
  unread: boolean,
): SessionStatusTone {
  if (session.status === 'running' || session.status === 'executing') return 'running';
  if (unread) return 'unread';
  return 'idle';
}