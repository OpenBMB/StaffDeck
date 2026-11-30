import { useState, type ReactNode } from 'react';
import { ImageOff } from 'lucide-react';

import CodeBlock from '@/components/CodeBlock';
import { API_BASE_URL, ApiError } from '@/api/client';
import type { StreamEvent } from '@/api/client';
import { formatClientDateTime } from '@/lib/timezone';
import type {
  ChatAttachmentRead,
  ChatMessage,
  ChatSession,
  ChatSessionEventRead,
  HarnessWorkspaceArtifact,
  KnowledgeCitation,
  ScheduledTaskDraftRead,
  ScheduledTaskRead,
  SuggestedMessageAction,
  UIConfigRead,
} from '@/types';

import {
  CHAT_MARKDOWN_CLASS,
  CHAT_MARKDOWN_IMAGE_CLASS,
  CHAT_MARKDOWN_IMAGE_LINK_CLASS,
  CHAT_MARKDOWN_IMAGE_MISSING_CLASS,
  CHAT_MARKDOWN_LINK_CLASS,
  CHAT_MD_TABLE_CLASS,
  CHAT_MD_TABLE_SCROLL_CLASS,
} from './chatPageStyles';
import type {
  A2UIBlock,
  A2UIField,
  A2UIFieldOption,
  A2UIFieldType,
  A2UIForm,
  ComposerAttachment,
  CotTraceIconName,
  DraftScheduleType,
  SessionSlot,
  TraceLine,
  TraceSkill,
  TraceTool,
  TurnTrace,
} from './chatTypes';
import { A2UI_FIELD_TYPES } from './chatTypes';
export {
  SELECTED_AGENT_STORAGE_KEY,
  SESSION_FILTER_STORAGE_PREFIX,
  sessionFilterStorageKey,
} from '@/lib/agent-scope-storage';

export const MODEL_CONFIG_STORAGE_PREFIX = 'skill_agent_selected_model_config';
export const SESSION_READ_STORAGE_PREFIX = 'skill_agent_session_read_at';
export const SIDEBAR_COLLAPSED_STORAGE_KEY = 'skill_agent_sidebar_collapsed';
export const RUNNING_EVENT_RECOVERY_WINDOW_MS = 600 * 1000;
/**
 * 人工接管回复相关的事件名。
 *
 * 这些事件的 payload 只有 `handoff_id` / `agent_id`，**没有 turn_id /
 * message_id**（`_apply_handoff_reply` 与 `_resume_human_handoff_worker` 写事件
 * 时就没带），所以 `eventTraceTurnId()` 返回空串，整个事件在 `traceEvents`
 * 那一步被当成「与轮次无关」丢掉 —— 线上表现是「owner 在待回答里回了，用户那边
 * 会话一动不动，手动刷新才出现」。它们不参与流式回放，只作为「消息列表脏了」
 * 的信号：出现没见过的就直接重拉消息。
 */
export const HANDOFF_PROJECTION_EVENTS: ReadonlySet<string> = new Set([
  'human_handoff_answered',
  'human_handoff_reply_projected',
  'human_handoff_resume_skipped',
]);

/** 这批事件里有没有「本端还没处理过的」；有就说明该重拉会话消息了。 */
export function hasUnseenHandoffProjection(
  events: readonly ChatSessionEventRead[],
  seenEventIds: ReadonlySet<string>,
): boolean {
  return events.some(
    (event) => HANDOFF_PROJECTION_EVENTS.has(event.event) && !seenEventIds.has(event.id),
  );
}
// 恢复轮询（syncTurnUntilAssistant / relay recovery）的总时长上限。
// 历史 600s 曾导致服务重启掐断进行中轮次后，前端空转轮询 10 分钟的请求洪水。
export const CHAT_STREAM_IDLE_TIMEOUT_MS = 60 * 1000;
// 事件恢复轮询发现「运行中」轮次但事件已静默超过该窗口（且本地无 SSE）→ 判定僵尸轮次，
// 本地注入「响应中断」收尾，不再进入 1.5s messages+trace 轮询。正常轮次在 LLM 长调用
// 期间也可能静默几十秒，但那只发生在本地有 SSE 的场景，不会走到这条恢复路径。
export const CHAT_ZOMBIE_TURN_SILENCE_MS = 45 * 1000;
export const CHAT_STREAM_IDLE_CHECK_INTERVAL_MS = 5 * 1000;
export const CHAT_STREAM_HEARTBEAT_GRACE_MS = 20 * 1000;
export const CHAT_TRACE_RECOVERY_WINDOW_MS = 10 * 60 * 1000;
export const STREAM_TERMINAL_EVENTS = new Set(['complete', 'done', 'stream_end', 'stream_cancelled', 'stream_interrupted', 'error', 'error_occurred']);
export const HIDDEN_GENERAL_SKILL_TRACE_PHASES = new Set(['replying']);
// 「技能说明已加载」是一次性状态而不是一次动作：模型重复 read 同一条技能时，
// 后端每次都发 instructions_loaded。若每次都新增一行，轨迹里会出现 4~5 条完全
// 相同的「已加载技能说明」，把真正的失败挤到屏幕外。这类阶段改用固定行 id
// 合并成一条，并在文案上标出重复次数。
export const GENERAL_SKILL_STATE_PHASES = new Set(['instructions_loaded']);
const DRAFT_SCHEDULE_TYPES = new Set<DraftScheduleType>(['once', 'daily', 'weekly', 'monthly']);
const DRAFT_SCHEDULE_TYPE_LABELS: Record<DraftScheduleType, string> = {
  once: '一次性',
  daily: '每天',
  weekly: '每周',
  monthly: '每月',
};
const DRAFT_WEEKDAY_LABELS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

export function sessionReadStorageKey(userId: string): string {
  return `${SESSION_READ_STORAGE_PREFIX}:${userId || 'anonymous'}`;
}

export function loadSessionReadTimes(userId: string): Record<string, string> {
  try {
    const raw = window.localStorage.getItem(sessionReadStorageKey(userId));
    if (!raw) return {};
    const parsed = JSON.parse(raw) as Record<string, string>;
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function persistSessionReadTimes(userId: string, values: Record<string, string>): void {
  window.localStorage.setItem(sessionReadStorageKey(userId), JSON.stringify(values));
}

export function isScheduledSession(session: ChatSession): boolean {
  return session.is_scheduled === true;
}

export function sessionHasUnreadReply(
  session: ChatSession,
  readTimes: Record<string, string>,
  activeSessionId?: string,
): boolean {
  if (session.id === activeSessionId) return false;
  const summary = session.summary || session.last_agent_question || '';
  if (!summary) return false;
  if (session.status === 'running' || session.status === 'executing') return false;
  const updatedAt = Date.parse(session.updated_at || '');
  const readAt = Date.parse(readTimes[session.id] || '');
  return Number.isFinite(updatedAt) && (!Number.isFinite(readAt) || updatedAt > readAt + 1000);
}

export function draftConversationKey(agentId: string): string {
  return `draft:${agentId}`;
}

export function isDraftConversationKey(id: string): boolean {
  return id.startsWith('draft:');
}

export function isMissingChatSessionError(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export function modelStorageKey(tenantId: string): string {
  return `${MODEL_CONFIG_STORAGE_PREFIX}:${tenantId}`;
}

export function modelDisplayName(model: { name?: string; model?: string }): string {
  return (model.name || model.model || '模型').trim();
}

export function modelDetailText(model: { name?: string; model?: string; provider?: string; is_default?: boolean }): string {
  const detail = model.model && model.model !== model.name ? model.model : model.provider || '';
  return model.is_default ? `${detail} · 默认` : detail;
}

export function normalizeMessageText(value?: string): string {
  return typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : '';
}

export function hasRenderableStreamingText(value?: string): boolean {
  return Array.from(normalizeMessageText(value)).length >= 2;
}

export function isQueuedChatMessage(messageItem: ChatMessage): boolean {
  return messageItem.role === 'user' && messageItem.metadata?.queued === true;
}

export function placeQueuedMessagesLast(messages: ChatMessage[]): ChatMessage[] {
  const timeline: ChatMessage[] = [];
  const queued: ChatMessage[] = [];
  const queuedTurnIds = new Set<string>();

  messages.forEach((messageItem) => {
    if (!isQueuedChatMessage(messageItem)) {
      timeline.push(messageItem);
      return;
    }
    const identity = messageItem.turnId || messageItem.id;
    if (queuedTurnIds.has(identity)) return;
    queuedTurnIds.add(identity);
    queued.push(messageItem);
  });

  return [...timeline, ...queued];
}

function renderBareLinks(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(?:https?:\/\/|www\.)[^\s<>"'`]+/gi;
  const trailingPunctuation = /[.,!?;:\uff0c\u3002\uff01\uff1f\uff1b\uff1a\u3001)\]}>]+$/;
  let cursor = 0;
  let index = 0;
  let match: RegExpExecArray | null;

  while ((match = pattern.exec(text)) !== null) {
    const candidate = match[0];
    const label = candidate.replace(trailingPunctuation, '');
    if (!label) continue;
    const href = safeExternalHttpUrl(/^www\./i.test(label) ? `https://${label}` : label);
    if (match.index > cursor) nodes.push(text.slice(cursor, match.index));
    if (href) {
      nodes.push(
        <a
          key={`${keyPrefix}-url-${index}`}
          className={CHAT_MARKDOWN_LINK_CLASS}
          href={href}
          target="_blank"
          rel="noreferrer"
        >
          {label}
        </a>,
      );
    } else {
      nodes.push(label);
    }
    const trailing = candidate.slice(label.length);
    if (trailing) nodes.push(trailing);
    cursor = match.index + candidate.length;
    index += 1;
  }

  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

export type MarkdownRenderOptions = {
  renderInternalLink?: (link: { label: string; href: string; key: string }) => ReactNode;
};

function safeExternalHttpUrl(value: string): string | null {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    return parsed.href;
  } catch {
    return null;
  }
}

/**
 * 链接末尾常被句子标点黏住（`https://a.com/x.`、`https://a.com/x，`）。
 * 这些不属于 URL，要剥掉再当 href，但要原样留在链接外面。
 */
const LINK_TRAILING_PUNCTUATION = /[.,!?;:\uff0c\u3002\uff01\uff1f\uff1b\uff1a\u3001)\]}>]+$/;

/**
 * 行内代码里只放了一个裸 URL 时，它其实是个链接。
 *
 * 模型很爱用反引号强调下载地址（`` `https://…/Outlook处理.reg` ``），而
 * `renderInlineMarkdown` 把 `` `…` `` 整体当 code token 直接吐 `<code>`，
 * **根本不会走到 renderBareLinks** —— 于是那句 URL 渲染成灰底等宽文字，
 * 看着像代码、完全点不了。用户报的"链接点不动"就是这条链路，之前只给
 * `<a>` 补样式当然无效：那个 `<a>` 压根没被创建过。
 *
 * 这里只回收「整段就是一个 URL」的行内代码，带空格/换行的仍当真正的代码片段。
 * 返回 { href, label }：label 剥掉尾部标点，href 用剥干净的地址。
 */
function codeSpanUrl(content: string): { href: string; label: string } | null {
  const text = content.trim();
  if (!text) return null;
  if (!/^(?:https?:\/\/|www\.)/i.test(text)) return null;
  if (/[\s<>"'`]/.test(text)) return null;
  const label = text.replace(LINK_TRAILING_PUNCTUATION, '');
  if (!label) return null;
  const href = safeExternalHttpUrl(/^www\./i.test(label) ? `https://${label}` : label);
  return href ? { href, label } : null;
}

/**
 * 图片 src 的白名单。
 *
 * 除 http(s) 外链外，还要放行**站内相对路径**：知识库原文档的配图存在
 * `/api/knowledge/assets/kasset_xxx?sig=xxx`（签名 URL，`<img>` 带不了
 * Authorization 头）。仍拒绝 `javascript:`、`data:` 和协议相对的 `//host/x.png`。
 */
function safeMediaUrl(value: string): string | null {
  const text = value.trim();
  if (!text) return null;
  if (text.startsWith('/') && !text.startsWith('//')) {
    // 知识库配图是 API 侧资源。前后端分域部署时 `<img src="/api/...">` 会打到前端
    // 域名上 404，所以这里补 API 基地址（同源部署时 API_BASE_URL 为空，原样返回）。
    return `${API_BASE_URL.replace(/\/+$/, '')}${text}`;
  }
  return safeExternalHttpUrl(text);
}

function ExternalMarkdownImage({ alt, src }: { alt: string; src: string }) {
  const [failed, setFailed] = useState(false);

  if (failed) {
    return (
      <span className={CHAT_MARKDOWN_IMAGE_MISSING_CLASS} title={`${alt}\n${src}`}>
        <ImageOff aria-hidden className="size-[12px] shrink-0" strokeWidth={1.8} />
        配图缺失
      </span>
    );
  }

  return (
    <a
      className={CHAT_MARKDOWN_IMAGE_LINK_CLASS}
      href={src}
      target="_blank"
      rel="noreferrer"
      aria-label={`查看图片：${alt}`}
    >
      <img
        className={CHAT_MARKDOWN_IMAGE_CLASS}
        src={src}
        alt={alt}
        loading="lazy"
        decoding="async"
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
      />
    </a>
  );
}

export function renderInlineMarkdown(
  text: string,
  keyPrefix: string,
  options: MarkdownRenderOptions = {},
): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(`[^`]*`|\*\*[^*]+?\*\*|!?\[[^\]\n]*\]\((?:[^()\n]|\([^()\n]*\))+\))/g;
  let cursor = 0;
  let index = 0;
  let match: RegExpExecArray | null;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > cursor) {
      nodes.push(...renderBareLinks(text.slice(cursor, match.index), `${keyPrefix}-${index}`));
    }
    const token = match[0];
    const key = `${keyPrefix}-inline-${index}`;
    if (token.startsWith('`') && token.endsWith('`')) {
      const codeContent = token.slice(1, -1);
      const codeLink = codeSpanUrl(codeContent);
      if (codeLink) {
        // 反引号包的裸 URL 还原成链接（见 codeSpanUrl 的说明）。尾部标点
        // 留在链接外，否则 href 会带上句号打开 404。
        const trailing = codeContent.trim().slice(codeLink.label.length);
        nodes.push(
          <a
            key={key}
            className={CHAT_MARKDOWN_LINK_CLASS}
            href={codeLink.href}
            target="_blank"
            rel="noreferrer"
          >
            {codeLink.label}
          </a>,
        );
        if (trailing) nodes.push(trailing);
      } else {
        nodes.push(<code key={key}>{codeContent}</code>);
      }
    } else if (token.startsWith('**') && token.endsWith('**')) {
      nodes.push(<strong key={key}>{renderInlineMarkdown(token.slice(2, -2), key, options)}</strong>);
    } else {
      const image = token.match(/^!\[([^\]]*)\]\(((?:[^()\n]|\([^()\n]*\))+)\)$/);
      if (image) {
        const alt = image[1].trim() || '图片';
        const src = safeMediaUrl(image[2].trim());
        if (src) {
          nodes.push(
            <ExternalMarkdownImage key={key} src={src} alt={alt} />,
          );
        } else {
          nodes.push(<span key={key}>{alt}</span>);
        }
        cursor = match.index + token.length;
        index += 1;
        continue;
      }
      const link = token.match(/^\[([^\]]*)\]\(((?:[^()\n]|\([^()\n]*\))+)\)$/);
      if (link) {
        const href = link[2].trim();
        const label = link[1] || href;
        const safeHref = safeExternalHttpUrl(href);
        if (safeHref) {
          nodes.push(
            <a
              key={key}
              className={CHAT_MARKDOWN_LINK_CLASS}
              href={safeHref}
              target="_blank"
              rel="noreferrer"
            >
              {label}
            </a>,
          );
        } else if (options.renderInternalLink) {
          nodes.push(options.renderInternalLink({ label, href, key }));
        } else {
          nodes.push(
            <span key={key} className="md-link-label" title={href}>
              {label}
            </span>,
          );
        }
      } else {
        nodes.push(token);
      }
    }
    cursor = match.index + token.length;
    index += 1;
  }

  if (cursor < text.length) {
    nodes.push(...renderBareLinks(text.slice(cursor), `${keyPrefix}-${index}`));
  }
  return nodes;
}

function softLineBreakSeparator(previousLine: string, currentLine: string): string {
  const previous = previousLine.trimEnd();
  const current = currentLine.trimStart();
  if (!previous || !current) return '';

  const previousCharacter = previous.charAt(previous.length - 1);
  const currentCharacter = current.charAt(0);
  const cjkCharacter = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
  return cjkCharacter.test(previousCharacter) || cjkCharacter.test(currentCharacter) ? '' : ' ';
}

function renderInlineLines(
  lines: string[],
  keyPrefix: string,
  preserveLineBreaks: boolean,
  options: MarkdownRenderOptions,
): ReactNode[] {
  return lines.flatMap((line, lineIndex) => {
    const renderedLine = preserveLineBreaks ? line : line.trim();
    const nodes = renderInlineMarkdown(renderedLine, `${keyPrefix}-line-${lineIndex}`, options);
    if (lineIndex === 0) return nodes;
    const separator = preserveLineBreaks
      ? <br key={`${keyPrefix}-br-${lineIndex}`} />
      : softLineBreakSeparator(lines[lineIndex - 1], line);
    return [separator, ...nodes];
  });
}

type MarkdownTableAlign = 'left' | 'center' | 'right';

function splitMarkdownTableRow(row: string): string[] {
  let text = row.trim();
  if (text.startsWith('|')) text = text.slice(1);
  if (text.endsWith('|')) text = text.slice(0, -1);

  const cells: string[] = [];
  let current = '';
  let inCode = false;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (char === '`') {
      inCode = !inCode;
      current += char;
      continue;
    }
    if (char === '\\' && text[index + 1] === '|') {
      current += '|';
      index += 1;
      continue;
    }
    if (char === '|' && !inCode) {
      cells.push(current.trim());
      current = '';
      continue;
    }
    current += char;
  }
  cells.push(current.trim());
  return cells;
}

function isMarkdownTableSeparator(line: string): boolean {
  const cells = splitMarkdownTableRow(line);
  return cells.length >= 2 && cells.every((cell) => /^:?-{3,}:?$/.test(cell.replace(/\s+/g, '')));
}

function markdownTableAlign(separatorCell: string): MarkdownTableAlign {
  const normalized = separatorCell.replace(/\s+/g, '');
  if (normalized.startsWith(':') && normalized.endsWith(':')) return 'center';
  if (normalized.endsWith(':')) return 'right';
  return 'left';
}

function isMarkdownTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false;
  const header = lines[index].trim();
  if (!header.includes('|')) return false;
  return splitMarkdownTableRow(header).length >= 2 && isMarkdownTableSeparator(lines[index + 1]);
}

function renderMarkdownTable(
  lines: string[],
  startIndex: number,
  key: string,
  options: MarkdownRenderOptions,
): { node: ReactNode; nextIndex: number } {
  const header = splitMarkdownTableRow(lines[startIndex]);
  const separator = splitMarkdownTableRow(lines[startIndex + 1]);
  const aligns = separator.map(markdownTableAlign);
  const rows: string[][] = [];
  let index = startIndex + 2;

  while (index < lines.length) {
    const row = lines[index].trim();
    if (!row || !row.includes('|') || isMarkdownTableSeparator(row)) break;
    const cells = splitMarkdownTableRow(row);
    if (cells.length < 2) break;
    rows.push(cells);
    index += 1;
  }

  const columnCount = Math.max(header.length, separator.length, ...rows.map((row) => row.length));
  const cellStyle = (cellIndex: number) => ({ textAlign: (aligns[cellIndex] || 'left') as MarkdownTableAlign });
  const renderCells = (cells: string[], rowKey: string) =>
    Array.from({ length: columnCount }, (_, cellIndex) => (
      <td key={`${rowKey}-${cellIndex}`} style={cellStyle(cellIndex)}>
        {renderInlineMarkdown(cells[cellIndex] || '', `${rowKey}-${cellIndex}`, options)}
      </td>
    ));

  return {
    nextIndex: index,
    node: (
      <div key={key} className={CHAT_MD_TABLE_SCROLL_CLASS}>
        <table className={CHAT_MD_TABLE_CLASS}>
          <thead>
            <tr>
              {Array.from({ length: columnCount }, (_, cellIndex) => (
                <th key={`${key}-head-${cellIndex}`} style={cellStyle(cellIndex)}>
                  {renderInlineMarkdown(header[cellIndex] || '', `${key}-head-${cellIndex}`, options)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={`${key}-row-${rowIndex}`}>{renderCells(row, `${key}-row-${rowIndex}`)}</tr>
            ))}
          </tbody>
        </table>
      </div>
    ),
  };
}

function isBlockBoundary(line: string): boolean {
  const trimmed = line.trim();
  return (
    trimmed.startsWith('```') ||
    /^(-{3,}|\*{3,}|_{3,})$/.test(trimmed) ||
    /^#{1,6}\s+/.test(trimmed) ||
    /^>\s?/.test(trimmed) ||
    /^[-*]\s+/.test(trimmed) ||
    /^\d+[.)]\s+/.test(trimmed)
  );
}

export function renderMarkdownBlocks(
  content: string,
  preserveLineBreaks = true,
  options: MarkdownRenderOptions = {},
): ReactNode[] {
  const lines = content.replace(/\r\n/g, '\n').split('\n');
  const blocks: ReactNode[] = [];
  let index = 0;
  let blockIndex = 0;
  let continuedOrderedListStart: number | null = null;

  const resetOrderedListSequence = () => {
    continuedOrderedListStart = null;
  };

  while (index < lines.length) {
    const line = lines[index];
    const trimmed = line.trim();
    const key = `md-${blockIndex}`;
    if (!trimmed) {
      index += 1;
      continue;
    }

    if (trimmed.startsWith('```')) {
      resetOrderedListSequence();
      const language = trimmed.slice(3).trim();
      const codeLines: string[] = [];
      index += 1;
      while (index < lines.length && !lines[index].trim().startsWith('```')) {
        codeLines.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1;
      blocks.push(
        <CodeBlock key={key} className="md-code-block" code={codeLines.join('\n')} language={language || undefined} />,
      );
      blockIndex += 1;
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      resetOrderedListSequence();
      blocks.push(<hr key={key} />);
      index += 1;
      blockIndex += 1;
      continue;
    }

    const heading = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      resetOrderedListSequence();
      const level = Math.min(heading[1].length, 4) as 1 | 2 | 3 | 4;
      const Tag = `h${level}` as keyof JSX.IntrinsicElements;
      blocks.push(<Tag key={key}>{renderInlineMarkdown(heading[2], key, options)}</Tag>);
      index += 1;
      blockIndex += 1;
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      resetOrderedListSequence();
      const quoteLines: string[] = [];
      while (index < lines.length && /^>\s?/.test(lines[index].trim())) {
        quoteLines.push(lines[index].trim().replace(/^>\s?/, ''));
        index += 1;
      }
      blocks.push(
        <blockquote key={key}>
          {renderMarkdownBlocks(quoteLines.join('\n'), preserveLineBreaks, options)}
        </blockquote>,
      );
      blockIndex += 1;
      continue;
    }

    if (isMarkdownTableStart(lines, index)) {
      resetOrderedListSequence();
      const table = renderMarkdownTable(lines, index, key, options);
      blocks.push(table.node);
      index = table.nextIndex;
      blockIndex += 1;
      continue;
    }

    if (/^[-*]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (index < lines.length && /^[-*]\s+/.test(lines[index].trim())) {
        items.push(lines[index].trim().replace(/^[-*]\s+/, ''));
        index += 1;
      }
      blocks.push(
        <ul key={key}>
          {items.map((item, itemIndex) => (
            <li key={`${key}-${itemIndex}`}>
              {renderInlineMarkdown(item, `${key}-${itemIndex}`, options)}
            </li>
          ))}
        </ul>,
      );
      blockIndex += 1;
      continue;
    }

    if (/^\d+[.)]\s+/.test(trimmed)) {
      const items: Array<{ marker: number; content: string }> = [];
      while (index < lines.length && /^\d+[.)]\s+/.test(lines[index].trim())) {
        const item = lines[index].trim().match(/^(\d+)[.)]\s+(.+)$/);
        if (!item) break;
        items.push({ marker: Number(item[1]), content: item[2] });
        index += 1;
      }
      const explicitStart = items[0]?.marker || 1;
      const listStart: number = explicitStart === 1 && continuedOrderedListStart !== null
        ? continuedOrderedListStart
        : explicitStart;
      blocks.push(
        <ol key={key} start={listStart === 1 ? undefined : listStart}>
          {items.map((item, itemIndex) => (
            <li key={`${key}-${itemIndex}`}>
              {renderInlineMarkdown(item.content, `${key}-${itemIndex}`, options)}
            </li>
          ))}
        </ol>,
      );
      continuedOrderedListStart = listStart + items.length;
      blockIndex += 1;
      continue;
    }

    resetOrderedListSequence();
    const paragraphLines: string[] = [];
    while (
      index < lines.length &&
      lines[index].trim() &&
      !isBlockBoundary(lines[index]) &&
      !isMarkdownTableStart(lines, index)
    ) {
      paragraphLines.push(lines[index]);
      index += 1;
    }
    blocks.push(
      <p key={key}>{renderInlineLines(paragraphLines, key, preserveLineBreaks, options)}</p>,
    );
    blockIndex += 1;
  }

  return blocks;
}

export function MarkdownMessage({
  content,
  preserveLineBreaks = true,
}: {
  content: string;
  preserveLineBreaks?: boolean;
}) {
  return <div className={CHAT_MARKDOWN_CLASS}>{renderMarkdownBlocks(content, preserveLineBreaks)}</div>;
}

export function traceSummaryIconName(_summary: { state: TraceLine['state'] }): CotTraceIconName {
  return 'execute';
}

export function traceLineIconName(line: TraceLine): CotTraceIconName {
  if (line.icon) return line.icon;
  if (line.kind === 'decision') return 'judge';
  if (line.kind === 'tool') return 'tool';
  if (line.kind === 'code') return 'generated';
  if (line.kind === 'thinking') return 'loading';
  return 'advance';
}

export function parseMessageTime(value?: string): number {
  if (!value) return 0;
  const normalized = /(?:z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value}Z`;
  const time = Date.parse(normalized);
  return Number.isFinite(time) ? time : 0;
}

function appendTurnAlias(aliases: string[], value: unknown): void {
  if (typeof value !== 'string') return;
  const normalized = value.trim();
  if (normalized && !aliases.includes(normalized)) aliases.push(normalized);
}

function metadataString(messageItem: ChatMessage, key: string): string | undefined {
  const value = messageItem.metadata?.[key];
  return typeof value === 'string' && value.trim() ? value.trim() : undefined;
}

export function messageTurnAliases(messageItem: ChatMessage): string[] {
  const aliases: string[] = [];
  appendTurnAlias(aliases, messageItem.turnId);
  appendTurnAlias(aliases, messageItem.turn_id);
  appendTurnAlias(aliases, metadataString(messageItem, 'turn_id'));
  appendTurnAlias(aliases, metadataString(messageItem, 'user_message_id'));
  appendTurnAlias(aliases, metadataString(messageItem, 'client_turn_id'));
  appendTurnAlias(aliases, messageItem.serverMessageId);
  if (messageItem.role === 'user') appendTurnAlias(aliases, messageItem.id);
  return aliases;
}

function preferredTurnAlias(messageItem: ChatMessage, aliases: string[]): string | undefined {
  if (messageItem.role === 'user' && !messageItem.id.startsWith('local_')) return messageItem.id;
  return aliases[0];
}

export function buildTurnAliasMap(messages: ChatMessage[]): Map<string, string> {
  const parent = new Map<string, string>();

  const find = (value: string): string => {
    const current = parent.get(value);
    if (!current) {
      parent.set(value, value);
      return value;
    }
    if (current === value) return value;
    const root = find(current);
    parent.set(value, root);
    return root;
  };

  const union = (canonical: string, alias: string) => {
    const canonicalRoot = find(canonical);
    const aliasRoot = find(alias);
    if (canonicalRoot !== aliasRoot) {
      parent.set(aliasRoot, canonicalRoot);
    }
  };

  messages.forEach((messageItem) => {
    const aliases = messageTurnAliases(messageItem);
    const canonical = preferredTurnAlias(messageItem, aliases);
    if (!canonical) return;
    aliases.forEach((alias) => union(canonical, alias));
  });

  const result = new Map<string, string>();
  parent.forEach((_value, key) => {
    result.set(key, find(key));
  });
  return result;
}

export function canonicalTurnIdForValue(turnId: string | null | undefined, aliasMap: Map<string, string>): string | undefined {
  const normalized = typeof turnId === 'string' ? turnId.trim() : '';
  if (!normalized) return undefined;
  return aliasMap.get(normalized) || normalized;
}

export function canonicalMessageTurnId(messageItem: ChatMessage, aliasMap: Map<string, string>): string | undefined {
  const aliases = messageTurnAliases(messageItem);
  for (const alias of aliases) {
    const canonical = aliasMap.get(alias);
    if (canonical) return canonical;
  }
  return effectiveMessageTurnId(messageItem);
}

function latestUserMessageForTurn(slot: SessionSlot, turnId?: string | null): ChatMessage | undefined {
  const messages = [...slot.serverMessages, ...slot.realtimeMessages];
  const aliasMap = buildTurnAliasMap(messages);
  const canonicalTurnId = canonicalTurnIdForValue(turnId, aliasMap);
  const scoped = messages.filter((messageItem) => (
    messageItem.role === 'user'
    && (!canonicalTurnId || canonicalMessageTurnId(messageItem, aliasMap) === canonicalTurnId)
  ));
  const candidates = scoped.length
    ? scoped
    : messages.filter((messageItem) => messageItem.role === 'user');
  return candidates.sort((left, right) => parseMessageTime(right.created_at) - parseMessageTime(left.created_at))[0];
}

function timestampAfterMessage(messageItem?: ChatMessage): string {
  const baseTime = messageItem ? parseMessageTime(messageItem.created_at) : 0;
  return new Date((baseTime > 0 ? baseTime : Date.now()) + 1).toISOString();
}

function hasServerMessageForTurn(messageItem: ChatMessage, serverMessages: ChatMessage[]): boolean {
  // 转接通知（"已转交给 X"）不算「这一轮服务端已经有同角色消息」。
  // 它和答案共享同一轮、同为 assistant 角色，但只是一句路由说明。若把它算进去，
  // 多智能体路径下 stream_end 时刚流式出来的答案会被判定为「服务端已有」而直接
  // 从 realtimeMessages 里删掉 → 答案瞬间消失，等 250ms 后 loadMessages 回来才重新
  // 出现（真实踩过：答案消失 2~3s 又冒出来）。hasAssistantMessageForTurn 早就排除了
  // 它，这里的口径必须一致。
  if (isDispatchNotice(messageItem)) return false;
  const messages = [...serverMessages, messageItem];
  const aliasMap = buildTurnAliasMap(messages);
  const messageTurnId = canonicalMessageTurnId(messageItem, aliasMap);
  if (!messageTurnId) return false;
  return serverMessages.some(
    (serverMessage) => (
      canonicalMessageTurnId(serverMessage, aliasMap) === messageTurnId
      && serverMessage.role === messageItem.role
      && !isDispatchNotice(serverMessage)
    ),
  );
}

export function sameRoleTurn(left: ChatMessage, right: ChatMessage): boolean {
  const aliasMap = buildTurnAliasMap([left, right]);
  const leftTurnId = canonicalMessageTurnId(left, aliasMap);
  const rightTurnId = canonicalMessageTurnId(right, aliasMap);
  return Boolean(leftTurnId && rightTurnId && leftTurnId === rightTurnId && left.role === right.role);
}

/**
 * 调度入口的「转接通知」气泡：由路由自己说出「已转交给 X」，成员答案紧跟在后面。
 *
 * 它和答案**共享同一个 turn**（否则排不到答案前面），所以任何「这一轮是不是
 * 已经有答案」的判定都必须把它排除——它只是一句转接说明，不是答案本身。
 */
export function isDispatchNotice(messageItem: ChatMessage): boolean {
  const raw = messageItem.metadata?.dispatch_notice;
  return Boolean(raw && typeof raw === 'object' && !Array.isArray(raw));
}

/** 转接通知的目标成员，用于渲染「路由」身份的气泡。 */
export function dispatchNoticeInfo(messageItem: ChatMessage): {
  memberName: string;
  memberAgentId?: string;
  intent?: string | null;
  confidence?: number | null;
} | null {
  const raw = messageItem.metadata?.dispatch_notice;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const memberName = typeof record.member_name === 'string' ? record.member_name.trim() : '';
  if (!memberName) return null;
  return {
    memberName,
    memberAgentId: typeof record.member_agent_id === 'string' ? record.member_agent_id : undefined,
    intent: typeof record.intent === 'string' ? record.intent : null,
    confidence: typeof record.confidence === 'number' ? record.confidence : null,
  };
}

export function hasAssistantMessageForTurn(slot: SessionSlot, turnId: string): boolean {
  if (!turnId) return false;
  const messages = [...slot.serverMessages, ...slot.realtimeMessages];
  const aliasMap = buildTurnAliasMap(messages);
  const canonicalTurnId = canonicalTurnIdForValue(turnId, aliasMap);
  return messages.some((messageItem) => (
    messageItem.role === 'assistant'
    && !messageItem.isStreaming
    && !isDispatchNotice(messageItem)
    && canonicalMessageTurnId(messageItem, aliasMap) === canonicalTurnId
    && Boolean(normalizeMessageText(messageItem.content))
  ));
}

export function hasAssistantCarrierForTurn(slot: SessionSlot, turnId: string): boolean {
  if (!turnId) return false;
  const messages = [...slot.serverMessages, ...slot.realtimeMessages];
  const aliasMap = buildTurnAliasMap(messages);
  const canonicalTurnId = canonicalTurnIdForValue(turnId, aliasMap);
  return messages.some((messageItem) => (
    messageItem.role === 'assistant'
    && !messageItem.isStreaming
    && !isDispatchNotice(messageItem)
    && canonicalMessageTurnId(messageItem, aliasMap) === canonicalTurnId
    && (
      Boolean(normalizeMessageText(messageItem.content))
      || messageItem.isError
      || messageItem.id.startsWith('__trace_')
    )
  ));
}

export function streamingMessageId(sessionId: string, turnId?: string | null): string {
  const normalizedTurnId = typeof turnId === 'string' ? turnId.trim() : '';
  return normalizedTurnId ? `__streaming_${sessionId}_${normalizedTurnId}` : `__streaming_${sessionId}`;
}

export function isStreamingMessageId(messageId: string, sessionId: string): boolean {
  const prefix = `__streaming_${sessionId}`;
  return messageId === prefix || messageId.startsWith(`${prefix}_`);
}

/**
 * 确保这一轮有一个流式气泡「载体」（用来挂 trace / 耗时）。
 *
 * **绝不能用空正文覆盖已有正文**（真实踩过）：`loadTraces` 每次刷新只要发现
 * 本轮有可见 trace 就会调这里，而它以前无条件写 `content: ''`。转接路径下
 * 子 turn 的增量早已把正文流进来（`stream.accumulated`），于是每轮 trace 轮询
 * 都会把答案正文清空一次、下一次 delta 又补回来 —— 用户看到的就是
 * 「答案流式输出完突然消失，几秒后又出现」（每 ~1.5s 闪一次）。
 *
 * 正确语义：只在没有气泡时新建一个空载体；已有气泡时**保留它的正文**，
 * 只补齐 id / turnId / isStreaming 这些结构字段。
 */
export function upsertStreamingTracePlaceholder(slot: SessionSlot, sessionId: string, turnId: string): boolean {
  if (!turnId) return false;
  const streamId = streamingMessageId(sessionId, turnId);
  const index = slot.realtimeMessages.findIndex((item) => item.id === streamId);
  if (index >= 0) {
    const current = slot.realtimeMessages[index];
    // 已有正文时是「有内容的流式气泡」，不是占位符：什么都不用改。
    if (current.turnId === turnId && current.isStreaming && normalizeMessageText(current.content)) {
      return false;
    }
    if (current.turnId === turnId && current.isStreaming) return false;
    const patched: ChatMessage = {
      ...current,
      id: streamId,
      turnId,
      // **关键：保留已有正文**，不要把 content 置空。
      content: current.content || '',
      created_at: current.created_at || timestampAfterMessage(latestUserMessageForTurn(slot, turnId)),
      isStreaming: true,
    };
    slot.realtimeMessages = [...slot.realtimeMessages];
    slot.realtimeMessages[index] = patched;
    return true;
  }
  slot.realtimeMessages = [
    ...slot.realtimeMessages,
    {
      id: streamId,
      turnId,
      role: 'assistant',
      content: '',
      created_at: timestampAfterMessage(latestUserMessageForTurn(slot, turnId)),
      isStreaming: true,
    },
  ];
  return true;
}

export function upsertTraceStatusPlaceholder(slot: SessionSlot, sessionId: string, turnId: string): boolean {
  if (!turnId) return false;
  const traceId = `__trace_${sessionId}_${turnId}`;
  const streamId = streamingMessageId(sessionId, turnId);
  const traceMessage: ChatMessage = {
    id: traceId,
    turnId,
    role: 'assistant',
    content: '',
    created_at: timestampAfterMessage(latestUserMessageForTurn(slot, turnId)),
    isStreaming: false,
  };
  const existingAliasMap = buildTurnAliasMap([...slot.serverMessages, ...slot.realtimeMessages, traceMessage]);
  const canonicalTraceTurnId = canonicalTurnIdForValue(turnId, existingAliasMap);
  const existingAssistantIndex = slot.realtimeMessages.findIndex((item) => (
    item.role === 'assistant'
    && item.id !== traceId
    && item.id !== streamId
    && canonicalMessageTurnId(item, existingAliasMap) === canonicalTraceTurnId
  ));
  if (existingAssistantIndex >= 0) return false;
  const index = slot.realtimeMessages.findIndex((item) => item.id === traceId);
  if (index >= 0) {
    const current = slot.realtimeMessages[index];
    if (current.turnId === traceMessage.turnId && current.content === traceMessage.content) return false;
    slot.realtimeMessages = [...slot.realtimeMessages];
    slot.realtimeMessages[index] = { ...current, ...traceMessage, created_at: current.created_at || traceMessage.created_at };
    return true;
  }
  const streamingIndex = slot.realtimeMessages.findIndex((item) => (
    item.id === streamId
    && canonicalMessageTurnId(item, existingAliasMap) === canonicalTraceTurnId
  ));
  if (streamingIndex >= 0) {
    const current = slot.realtimeMessages[streamingIndex];
    slot.realtimeMessages = slot.realtimeMessages.filter((item, itemIndex) => (
      itemIndex === streamingIndex
      || !(
        item.turnId === turnId
        && item.role === 'assistant'
        && (item.id === traceId || item.id === streamId)
      )
    ));
    const nextIndex = slot.realtimeMessages.findIndex((item) => item === current);
    slot.realtimeMessages[nextIndex] = {
      ...current,
      id: traceId,
      isStreaming: false,
      created_at: current.created_at || traceMessage.created_at,
    };
    return true;
  }
  slot.realtimeMessages = [
    ...slot.realtimeMessages.filter((item) => item.id !== streamId || item.turnId !== turnId),
    traceMessage,
  ];
  return true;
}

export function explicitMessageTurnId(messageItem: ChatMessage): string | undefined {
  const camelTurnId = typeof messageItem.turnId === 'string' ? messageItem.turnId.trim() : '';
  if (camelTurnId) return camelTurnId;
  const snakeTurnId = typeof messageItem.turn_id === 'string' ? messageItem.turn_id.trim() : '';
  return snakeTurnId || undefined;
}

export function effectiveMessageTurnId(messageItem: ChatMessage): string | undefined {
  return explicitMessageTurnId(messageItem) || (messageItem.role === 'user' ? messageItem.id : undefined);
}

export function explicitStreamTurnId(data: Record<string, unknown>, fallbackTurnId: string): string {
  const turnId = typeof data.turn_id === 'string' ? data.turn_id.trim() : '';
  if (turnId) return turnId;
  const userMessageId = typeof data.user_message_id === 'string' ? data.user_message_id.trim() : '';
  if (userMessageId) return userMessageId;
  return fallbackTurnId;
}

export function eventTraceTurnId(event: ChatSessionEventRead): string {
  const data = isPlainRecord(event.data) ? event.data : {};
  const explicit = explicitStreamTurnId(data, '');
  if (explicit) return explicit;
  if (event.event === 'user_message_received') {
    return typeof data.message_id === 'string' ? data.message_id.trim() : '';
  }
  return '';
}

export function normalizeSessionEventForStream(event: ChatSessionEventRead): StreamEvent {
  const data = isPlainRecord(event.data) ? event.data : {};
  if (event.event === 'stream_status') {
    return { event: 'status', data };
  }
  if (event.event === 'router_decision_created') {
    return { event: 'router_decision', data };
  }
  if (event.event === 'assistant_message_created') {
    const content = typeof data.reply === 'string' ? data.reply : '';
    return { event: 'stream_replace', data: { ...data, content } };
  }
  return { event: event.event, data };
}

export function isTerminalSessionEvent(
  event: ChatSessionEventRead,
  isTerminalStreamEvent: (event: ChatSessionEventRead) => boolean,
): boolean {
  if (event.event === 'assistant_message_created') return true;
  return isTerminalStreamEvent(event);
}

export function shouldDeferPersistedEventToLiveStream(
  eventName: string,
  liveStreamOwnsTurn: boolean,
): boolean {
  if (!liveStreamOwnsTurn) return false;
  if (eventName === 'assistant_message_created') return false;
  return !STREAM_TERMINAL_EVENTS.has(eventName);
}

export function attachTurnIdsToServerMessages(
  serverMessages: ChatMessage[],
  realtimeMessages: ChatMessage[],
): ChatMessage[] {
  const realtimeTurnIdsByServerId = new Map(
    realtimeMessages
      .filter((item) => item.turnId && item.serverMessageId)
      .map((item) => [item.serverMessageId as string, item.turnId as string]),
  );

  return serverMessages.map((messageItem) => {
    const turnId = explicitMessageTurnId(messageItem) || realtimeTurnIdsByServerId.get(messageItem.id);
    if (turnId) return { ...messageItem, turnId };
    if (messageItem.role === 'user') return { ...messageItem, turnId: messageItem.id };
    return messageItem;
  });
}

function shouldKeepRealtimeMessage(
  messageItem: ChatMessage,
  serverMessages: ChatMessage[],
  latestServerTime: number,
  activeTurnId?: string | null,
): boolean {
  if (messageItem.role === 'user' && messageItem.metadata?.queued === true) return true;
  if (messageItem.isStreaming) {
    const aliasMap = buildTurnAliasMap([...serverMessages, messageItem]);
    const messageTurnId = canonicalMessageTurnId(messageItem, aliasMap);
    const activeCanonicalTurnId = canonicalTurnIdForValue(activeTurnId, aliasMap);
    return !messageTurnId || !activeCanonicalTurnId || messageTurnId === activeCanonicalTurnId;
  }
  if (hasServerMessageForTurn(messageItem, serverMessages)) return false;
  if (messageItem.serverMessageId && serverMessages.some((serverMessage) => serverMessage.id === messageItem.serverMessageId)) {
    return false;
  }
  if (
    messageItem.role === 'assistant'
    && (
      Boolean(normalizeMessageText(messageItem.content))
      || messageItem.isError
      || messageItem.id.startsWith('__trace_')
    )
  ) {
    return true;
  }
  if (activeTurnId) {
    const aliasMap = buildTurnAliasMap([...serverMessages, messageItem]);
    const messageTurnId = canonicalMessageTurnId(messageItem, aliasMap);
    const activeCanonicalTurnId = canonicalTurnIdForValue(activeTurnId, aliasMap);
    if (messageTurnId && activeCanonicalTurnId && messageTurnId === activeCanonicalTurnId) return true;
  }
  if (!latestServerTime) return true;
  return parseMessageTime(messageItem.created_at) > latestServerTime;
}

export { shouldKeepRealtimeMessage, hasServerMessageForTurn, latestUserMessageForTurn, timestampAfterMessage };

export function computeMergedMessages(slot: SessionSlot, activeTurnId?: string | null): ChatMessage[] {
  const serverIds = new Set(slot.serverMessages.map((item) => item.id));
  const latestServerTime = Math.max(0, ...slot.serverMessages.map((item) => parseMessageTime(item.created_at)));
  const extras = slot.realtimeMessages.filter((item) => {
    if (serverIds.has(item.id)) return false;
    return shouldKeepRealtimeMessage(item, slot.serverMessages, latestServerTime, activeTurnId);
  });
  const combined = [
    ...slot.serverMessages.map((messageItem, index) => ({ messageItem, index, source: 'server' as const })),
    ...extras.map((messageItem, index) => ({ messageItem, index: slot.serverMessages.length + index, source: 'realtime' as const })),
  ];
  const aliasMap = buildTurnAliasMap(combined.map((entry) => entry.messageItem));
  const turnStarts = new Map<string, number>();
  combined.forEach(({ messageItem }) => {
    if (messageItem.role !== 'user') return;
    const turnId = canonicalMessageTurnId(messageItem, aliasMap);
    if (!turnId) return;
    const createdAt = parseMessageTime(messageItem.created_at);
    const previous = turnStarts.get(turnId);
    if (previous === undefined || createdAt < previous) {
      turnStarts.set(turnId, createdAt);
    }
  });
  combined.forEach(({ messageItem }) => {
    const turnId = canonicalMessageTurnId(messageItem, aliasMap);
    if (!turnId || turnStarts.has(turnId)) return;
    turnStarts.set(turnId, parseMessageTime(messageItem.created_at));
  });
  const roleOrder: Record<ChatMessage['role'], number> = {
    user: 0,
    assistant: 1,
    tool: 2,
    system: 3,
  };

  const sorted = combined
    .sort((left, right) => {
      const leftQueued = left.messageItem.role === 'user' && left.messageItem.metadata?.queued === true;
      const rightQueued = right.messageItem.role === 'user' && right.messageItem.metadata?.queued === true;
      if (leftQueued !== rightQueued) return leftQueued ? 1 : -1;
      const leftTurnId = canonicalMessageTurnId(left.messageItem, aliasMap);
      const rightTurnId = canonicalMessageTurnId(right.messageItem, aliasMap);
      const leftTurnStart = leftTurnId ? turnStarts.get(leftTurnId) : undefined;
      const rightTurnStart = rightTurnId ? turnStarts.get(rightTurnId) : undefined;
      const leftSortTime = leftTurnStart ?? parseMessageTime(left.messageItem.created_at);
      const rightSortTime = rightTurnStart ?? parseMessageTime(right.messageItem.created_at);
      if (leftSortTime !== rightSortTime) return leftSortTime - rightSortTime;
      // 同一轮内：转接通知（路由说的「已转交给 X」）永远排在成员的答案之前。
      // 不能只靠时间戳——实时流里答案的 created_at 锚在用户消息上，比通知更早，
      // 靠时间排会把答案顶到通知前面（真实踩过）。
      // **只在两条都是 assistant 时才生效**：否则「通知 vs 用户消息」也会命中
      // 这条规则，把通知顶到用户消息前面（真实踩过）。
      if (left.messageItem.role === 'assistant' && right.messageItem.role === 'assistant') {
        const leftNotice = isDispatchNotice(left.messageItem);
        const rightNotice = isDispatchNotice(right.messageItem);
        if (leftNotice !== rightNotice) return leftNotice ? -1 : 1;
      }
      if (leftTurnId && leftTurnId === rightTurnId && left.messageItem.role !== right.messageItem.role) {
        return (roleOrder[left.messageItem.role] ?? 3) - (roleOrder[right.messageItem.role] ?? 3);
      }
      return (
        parseMessageTime(left.messageItem.created_at) - parseMessageTime(right.messageItem.created_at) ||
        left.index - right.index
      );
    });

  const selectedAssistantByTurn = new Map<string, { messageItem: ChatMessage; index: number; source: 'server' | 'realtime' }>();
  const assistantRank = (entry: { messageItem: ChatMessage; source: 'server' | 'realtime' }) => {
    const content = normalizeMessageText(entry.messageItem.content);
    let rank = 0;
    if (entry.source === 'server') rank += 100;
    if (content) rank += 60;
    if (entry.messageItem.isStreaming && (!activeTurnId || entry.messageItem.turnId === activeTurnId)) rank += 40;
    if (!entry.messageItem.isStreaming) rank += 10;
    return rank;
  };
  sorted.forEach((entry) => {
    if (entry.messageItem.role !== 'assistant') return;
    // 转接通知和答案共享同一轮，但它是**独立气泡**（路由说的话），
    // 绝不能进「同一轮只保留一条 assistant」的竞争，否则会被答案挤掉。
    if (isDispatchNotice(entry.messageItem)) return;
    const turnId = canonicalMessageTurnId(entry.messageItem, aliasMap);
    if (!turnId) return;
    const previous = selectedAssistantByTurn.get(turnId);
    if (!previous || assistantRank(entry) >= assistantRank(previous)) {
      selectedAssistantByTurn.set(turnId, entry);
    }
  });

  // 同一轮只保留**一条**「已转交给 X」气泡。上游已经按 id / alias 判重，但
  // notice 会从三条路进来（SSE 实时、会话事件回放、刷新后服务端消息池），
  // 任一条路径漏判就会在同一轮叠出两条，用户看到就是「有两段转接记录」。
  // 这里做渲染层兜底：按 canonical turn id 归组，每组只放第一条通过。
  const seenNoticeTurns = new Set<string>();
  return sorted
    .filter((entry) => {
      if (entry.messageItem.role !== 'assistant') return true;
      // 转接通知不参与上面的「一条 assistant」选举，所以这里也必须放行，
      // 否则它会被当作落选者剔除，只剩答案一条（真实踩过）。
      if (isDispatchNotice(entry.messageItem)) {
        const noticeTurnId = canonicalMessageTurnId(entry.messageItem, aliasMap)
          || entry.messageItem.turnId
          || metadataString(entry.messageItem, 'client_turn_id')
          || '';
        // 认不出轮次时不抑制（宁可多显示也不能把唯一的通知吞掉）。
        if (!noticeTurnId) return true;
        if (seenNoticeTurns.has(noticeTurnId)) return false;
        seenNoticeTurns.add(noticeTurnId);
        return true;
      }
      const turnId = canonicalMessageTurnId(entry.messageItem, aliasMap);
      if (!turnId) return true;
      return selectedAssistantByTurn.get(turnId)?.messageItem === entry.messageItem;
    })
    .map((item) => item.messageItem);
}

function publicStreamPhase(data: Record<string, unknown>): string {
  const phase = typeof data.phase === 'string' ? data.phase : '';
  const text = typeof data.text === 'string' ? data.text : '';
  if (phase === 'error') return text || '请求失败';
  if (phase === 'preparing') return text || '正在整理上下文';
  if (phase === 'scheduled_task_draft') return text || '生成定时任务草案';
  if (phase === 'faq') return text || '检索 FAQ';
  if (isKnowledgeTracePhase(phase)) return text || knowledgeTraceText(data);
  return '正在思考';
}

export { publicStreamPhase };

type RecoverableTraceProgress = {
  id?: string;
  kind?: string;
  text?: string;
  detail?: string | null;
  code?: string | null;
  output?: string | null;
  state?: string;
};

function hasRecoverableTraceProgress(lines: RecoverableTraceProgress[]): boolean {
  return lines.some((line) => {
    if (!line) return false;
    if (line.state && line.state !== 'running') return false;
    if (line.detail || line.code || line.output) return true;
    if (line.kind && line.kind !== 'decision') return true;
    const text = String(line.text || '').trim();
    return Boolean(text);
  });
}

export function hasRecoverableEventProgress(events: ChatSessionEventRead[]): boolean {
  return events.some((event) => {
    if (event.event === 'memory_recalled') return false;
    if (event.event === 'router_decision_created') {
      const data = isPlainRecord(event.data) ? event.data : {};
      const intent = typeof data.user_intent === 'string' ? data.user_intent.trim() : '';
      const reason = typeof data.reason === 'string' ? data.reason.trim() : '';
      const decision = typeof data.decision === 'string' ? data.decision.trim() : '';
      return Boolean(intent || reason || decision);
    }
    return true;
  });
}

export function isRecoverableRunningTrace(row: { completed_at?: string | null; lines: RecoverableTraceProgress[]; started_at: string }): boolean {
  if (row.completed_at) return false;
  const startedAt = parseMessageTime(row.started_at);
  if (startedAt <= 0) return false;
  if (Date.now() - startedAt > CHAT_TRACE_RECOVERY_WINDOW_MS) return false;
  const lines = row.lines || [];
  return hasRecoverableTraceProgress(lines);
}

const KNOWLEDGE_TRACE_PHASES = new Set([
  'knowledge',
  'okf_route',
  'okf_only',
  'document_route',
  'document_route_lexical',
  'bucket_route',
  'bucket_route_lexical',
  'section_expand',
  'read_chunks',
  'evidence_pack',
  'no_visible_knowledge',
  'no_documents',
  'no_buckets',
]);

export function isKnowledgeTracePhase(phase: string): boolean {
  return KNOWLEDGE_TRACE_PHASES.has(phase);
}

export function knowledgeTraceText(data: Record<string, unknown>): string {
  const raw = typeof data.message === 'string'
    ? data.message
    : typeof data.text === 'string'
      ? data.text
      : '';
  if (!raw) return '检索知识库';
  return raw;
}

export function knowledgeTraceLineId(data: Record<string, unknown>): string {
  const rawQuery = isPlainRecord(data.query) && typeof data.query.query === 'string'
    ? data.query.query
    : typeof data.query === 'string'
      ? data.query
      : '';
  const query = rawQuery.trim().replace(/\s+/g, ' ');
  return query ? `knowledge_lookup_${query}` : 'knowledge_lookup';
}

export function knowledgeTraceDetail(data: Record<string, unknown>): string | undefined {
  const query = isPlainRecord(data.query) && typeof data.query.query === 'string' ? data.query.query : '';
  const parts = [
    query ? `查询：${query}` : '',
    typeof data.selected_count === 'number' ? `命中知识图谱 ${data.selected_count} 个` : '',
    typeof data.candidate_count === 'number' ? `候选 ${data.candidate_count} 个` : '',
    typeof data.chunk_count === 'number' ? `读取 ${data.chunk_count} 个片段` : '',
    typeof data.evidence_count === 'number' ? `整理 ${data.evidence_count} 条证据` : '',
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : undefined;
}

export function knowledgeResultTraceDetail(data: Record<string, unknown>): string | undefined {
  const concepts = Array.isArray(data.selected_concepts) ? data.selected_concepts.length : 0;
  const chunks = Array.isArray(data.chunks) ? data.chunks.length : 0;
  const evidence = Array.isArray(data.evidence_pack) ? data.evidence_pack.length : 0;
  const parts = [
    concepts ? `命中知识图谱 ${concepts} 个` : '',
    chunks ? `读取 ${chunks} 个片段` : '',
    evidence ? `生成 ${evidence} 条引用候选` : '',
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : undefined;
}

export function normalizeTraceSkill(value: unknown): TraceSkill | null {
  if (!value || typeof value !== 'object') return null;
  const item = value as Record<string, unknown>;
  const skillId = typeof item.skillId === 'string' ? item.skillId : '';
  if (!skillId) return null;
  return {
    skillId,
    name: typeof item.name === 'string' ? item.name : skillId,
    stepId: typeof item.stepId === 'string' ? item.stepId : undefined,
    state: typeof item.state === 'string' ? item.state : undefined,
  };
}

export function streamSkillLabel(data: Record<string, unknown>, skill: TraceSkill): string {
  if (skill.state === 'suspended') return '挂起SOP';
  if (skill.state === 'pending') return '等待SOP';
  const decision = typeof data.runtimeDecision === 'string' ? data.runtimeDecision : '';
  const fromSkillId = typeof data.fromSkillId === 'string' ? data.fromSkillId : '';
  const toSkillId = typeof data.toSkillId === 'string' ? data.toSkillId : '';
  if (decision === 'start_skill' || decision === 'start_new_task') return '选择SOP';
  if (decision === 'suspend_current_and_start_new_skill') return '切换SOP';
  if (
    (decision === 'answer_related_question_then_resume' || decision === 'answer_chitchat_then_resume')
    && fromSkillId
    && toSkillId
    && fromSkillId !== toSkillId
  ) return '切换SOP';
  if (decision === 'exit_current_skill') return '恢复SOP';
  return '推进SOP';
}

export function normalizeTraceTool(value: unknown): TraceTool | null {
  if (!value || typeof value !== 'object') return null;
  const item = value as Record<string, unknown>;
  const toolId = typeof item.toolId === 'string' ? item.toolId : '';
  if (!toolId) return null;
  return {
    toolId,
    toolCallId: typeof item.toolCallId === 'string' ? item.toolCallId : undefined,
    toolName: typeof item.toolName === 'string' ? item.toolName : toolId,
    rawToolName: typeof item.rawToolName === 'string' ? item.rawToolName : toolId,
    success: typeof item.success === 'boolean' ? item.success : undefined,
    isError: typeof item.isError === 'boolean' ? item.isError : undefined,
    content: item.content,
  };
}

function shortTraceValue(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

export function toolTraceDetail(tool: TraceTool): string | undefined {
  const content = tool.content && typeof tool.content === 'object' ? tool.content as Record<string, unknown> : null;
  const data = content?.data && typeof content.data === 'object' ? content.data as Record<string, unknown> : null;
  const parts = [
    tool.rawToolName && tool.rawToolName !== tool.toolName ? tool.rawToolName : '',
    shortTraceValue(data?.source),
    data?.found === false ? '未命中' : data?.found === true ? '已命中' : '',
    shortTraceValue(data?.miss_reason),
    shortTraceValue(data?.recommendation),
  ].filter(Boolean);
  return parts.length > 0 ? parts.join(' · ') : undefined;
}

export function reflectionTraceDetail(data: Record<string, unknown>): string | undefined {
  const parts = [
    typeof data.reason === 'string' ? data.reason : '',
    typeof data.target_tool_name === 'string' ? `工具 ${data.target_tool_name}` : '',
    typeof data.target_skill_id === 'string' ? `SOP ${data.target_skill_id}` : '',
    typeof data.target_step_id === 'string' ? `步骤 ${data.target_step_id}` : '',
  ].filter(Boolean);
  return parts.length > 0 ? parts.join(' · ') : undefined;
}

function streamErrorText(data: Record<string, unknown>, eventName: string): string {
  const code = typeof data.code === 'string' ? data.code.trim() : '';
  if (code === 'LLM_ERROR') return '模型调用失败';
  if (eventName === 'stream_interrupted') return '响应生成中断';
  if (code) return `执行失败 ${code}`;
  const errorType = typeof data.error_type === 'string' ? data.error_type.trim() : '';
  return errorType ? `执行失败 ${errorType}` : '执行失败';
}

function streamErrorDetail(data: Record<string, unknown>): string | undefined {
  const parts = [
    typeof data.code === 'string' ? data.code.trim() : '',
    typeof data.error_type === 'string' ? data.error_type.trim() : '',
    typeof data.message === 'string' ? data.message.trim() : '',
    typeof data.reason === 'string' ? data.reason.trim() : '',
    typeof data.text === 'string' ? data.text.trim() : '',
  ].filter(Boolean);
  const deduped = parts.filter((part, index) => parts.indexOf(part) === index);
  return deduped.length > 0 ? deduped.join(' · ').slice(0, 2000) : undefined;
}

export function streamErrorTraceLine(data: Record<string, unknown>, eventName: string): TraceLine {
  const code = typeof data.code === 'string' ? data.code.trim() : '';
  const errorType = typeof data.error_type === 'string' ? data.error_type.trim() : '';
  const key = code || errorType || eventName || 'error';
  return {
    id: eventName === 'stream_interrupted' ? 'generation_interrupted' : `error_${key}`,
    kind: 'decision',
    text: streamErrorText(data, eventName),
    detail: streamErrorDetail(data),
    state: 'failed',
    icon: 'loading',
  };
}

export function routerDecisionTraceLine(data: Record<string, unknown>): TraceLine {
  const intent = typeof data.user_intent === 'string' ? data.user_intent.trim() : '';
  const decision = typeof data.decision === 'string' ? data.decision.trim() : '';
  const skillId = typeof data.target_skill_id === 'string' ? data.target_skill_id.trim() : '';
  const stepId = typeof data.target_step_id === 'string' ? data.target_step_id.trim() : '';
  const reason = typeof data.reason === 'string' ? data.reason.trim() : '';
  const detail = [reason, skillId ? `目标SOP ${skillId}` : '', stepId ? `目标节点 ${stepId}` : '']
    .filter(Boolean)
    .join(' · ');
  return {
    id: 'decision_router',
    kind: 'decision',
    text: intent ? `判断意图 ${intent}` : decision ? `判断意图 ${decision}` : '判断意图',
    detail: detail || undefined,
    state: 'completed',
    icon: 'judge',
  };
}

export function stepResultTraceLine(data: Record<string, unknown>): TraceLine {
  const toolCall = isPlainRecord(data.tool_call) ? data.tool_call : undefined;
  const knowledgeQuery = isPlainRecord(data.knowledge_query) ? data.knowledge_query : undefined;
  const nextStepId = typeof data.next_step_id === 'string' ? data.next_step_id.trim() : '';
  const reply = typeof data.reply === 'string' ? data.reply.trim() : '';
  const toolName = typeof toolCall?.name === 'string' ? toolCall.name.trim() : '';
  const knowledgeQueryText = typeof knowledgeQuery?.query === 'string' ? knowledgeQuery.query.trim() : '';
  const detail = [
    nextStepId ? `下一节点 ${nextStepId}` : '',
    knowledgeQueryText ? `查询：${knowledgeQueryText}` : '',
    !toolName && !knowledgeQueryText && reply ? reply.slice(0, 80) : '',
  ].filter(Boolean).join(' · ');

  if (toolName) {
    return {
      id: `decision_step_tool_${toolName}`,
      kind: 'decision',
      text: `决定调用工具 ${toolName}`,
      detail: detail || undefined,
      state: 'running',
      icon: 'tool',
    };
  }
  if (knowledgeQueryText) {
    return {
      id: 'decision_step_knowledge',
      kind: 'decision',
      text: '决定查询知识库',
      detail: detail || undefined,
      state: 'running',
      icon: 'advance',
    };
  }
  return {
    id: 'decision_step_result',
    kind: 'decision',
    text: nextStepId ? '决定下一步' : '完成步骤判断',
    detail: detail || undefined,
    state: 'completed',
    icon: 'advance',
  };
}

export function formatTraceDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return '';
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds - minutes * 60);
  return `${minutes}m ${String(rest).padStart(2, '0')}s`;
}

export function mergeTraceLine(existing: TraceLine, incoming: TraceLine): TraceLine {
  const keepExistingContent = incoming.provisional === true && existing.provisional !== true;
  const nextState =
    existing.state !== 'running' && incoming.state === 'running'
      ? existing.state
      : incoming.state;
  return {
    ...existing,
    ...incoming,
    text: keepExistingContent ? existing.text : incoming.text || existing.text,
    detail: keepExistingContent ? existing.detail : incoming.detail ?? existing.detail,
    code: incoming.code ?? existing.code,
    language: incoming.language ?? existing.language,
    output: incoming.output ?? existing.output,
    outputLanguage: incoming.outputLanguage ?? existing.outputLanguage,
    outputTitle: incoming.outputTitle ?? existing.outputTitle,
    state: nextState,
    provisional: incoming.provisional === true && existing.provisional === true,
    durationMs: incoming.durationMs ?? existing.durationMs,
    startedAt: existing.startedAt ?? incoming.startedAt,
    completedAt: incoming.completedAt ?? existing.completedAt,
  };
}

export function mergeTurnTraceSnapshot(existing: TurnTrace | undefined, incoming: TurnTrace): TurnTrace {
  if (!existing) return incoming;

  const existingById = new Map(existing.lines.map((line) => [line.id, line]));
  const incomingIds = new Set(incoming.lines.map((line) => line.id));
  const mergedLines = incoming.lines.map((line) => {
    const previous = existingById.get(line.id);
    return previous ? mergeTraceLine(previous, line) : line;
  });

  const incomingStillRunning = !incoming.completedAt;
  if (incomingStillRunning) {
    existing.lines.forEach((line) => {
      if (!incomingIds.has(line.id) && !line.placeholder) {
        mergedLines.push(line);
      }
    });
  }

  const startedAt = existing.startedAt > 0 && incoming.startedAt > 0
    ? Math.min(existing.startedAt, incoming.startedAt)
    : existing.startedAt || incoming.startedAt;

  return {
    lines: mergedLines.slice(-80),
    startedAt,
    completedAt: incoming.completedAt || existing.completedAt,
    durationMs: incoming.durationMs ?? existing.durationMs,
    firstTokenMs: incoming.firstTokenMs ?? existing.firstTokenMs,
  };
}

export function formatTracePayload(value: unknown): string {
  if (value === undefined || value === null || value === '') return '';
  if (typeof value === 'string') {
    try {
      return JSON.stringify(JSON.parse(value), null, 2);
    } catch {
      return value;
    }
  }
  return JSON.stringify(value, null, 2);
}

export function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

function tracePayloadLanguage(value: string): string {
  if (!value.trim()) return 'text';
  try {
    JSON.parse(value);
    return 'json';
  } catch {
    return 'text';
  }
}


export function harnessEventTraceLine(
  eventName: string,
  data: Record<string, unknown>,
): TraceLine | null {
  const frameId = typeof data.task_frame_id === 'string' && data.task_frame_id.trim()
    ? data.task_frame_id.trim()
    : 'current';
  const iteration = typeof data.iteration === 'number' || typeof data.iteration === 'string'
    ? String(data.iteration)
    : '';
  const toolName = typeof data.tool_name === 'string' ? data.tool_name.trim() : '';

  if (eventName === 'task_frame_started') {
    const kind = typeof data.kind === 'string' ? data.kind : 'conversation';
    const skillName = typeof data.skill_name === 'string' && data.skill_name.trim()
      ? data.skill_name.trim()
      : (typeof data.skill_id === 'string' ? data.skill_id.trim() : '');
    const stepId = typeof data.step_id === 'string' ? data.step_id.trim() : '';
    return {
      id: `harness_frame_${frameId}`,
      kind: kind === 'sop' ? 'skill' : 'decision',
      text: kind === 'sop' && skillName ? `开始SOP ${skillName}` : '开始执行任务',
      detail: [
        kind === 'sop' ? 'SOP TaskFrame' : '对话 TaskFrame',
        stepId ? `步骤 ${stepId}` : '',
        typeof data.step_timeout_seconds === 'number'
          ? `单步上限 ${data.step_timeout_seconds} 秒`
          : '',
        typeof data.harness_max_actions === 'number'
          ? `Harness 最多 ${data.harness_max_actions} 轮`
          : '',
      ]
        .filter(Boolean)
        .join(' · '),
      state: 'running',
      icon: kind === 'sop' ? 'advance' : 'execute',
    };
  }
  if (eventName === 'harness_step_timeout') {
    const timeoutSeconds = typeof data.timeout_seconds === 'number' ? data.timeout_seconds : undefined;
    const actionCount = typeof data.action_count === 'number' ? data.action_count : undefined;
    return {
      id: `harness_timeout_${frameId}`,
      kind: 'skill',
      text: 'SOP 单步运行超时',
      detail: [
        timeoutSeconds === undefined ? '' : `上限 ${timeoutSeconds} 秒`,
        actionCount === undefined ? '' : `已执行 ${actionCount} 个动作`,
      ].filter(Boolean).join(' · '),
      state: 'failed',
      icon: 'loading',
    };
  }
  if (eventName === 'task_frame_finished') {
    const kind = typeof data.kind === 'string' ? data.kind : 'conversation';
    const skillName = typeof data.skill_name === 'string' && data.skill_name.trim()
      ? data.skill_name.trim()
      : (typeof data.skill_id === 'string' ? data.skill_id.trim() : '');
    const stepId = typeof data.step_id === 'string' ? data.step_id.trim() : '';
    const status = typeof data.status === 'string' ? data.status : 'completed';
    const failed = ['failed', 'blocked', 'cancelled'].includes(status);
    const actionCount = typeof data.action_count === 'number' ? data.action_count : undefined;
    const text = kind === 'sop' && skillName
      ? (failed
        ? `SOP执行失败 ${skillName}`
        : (status === 'awaiting_user'
          ? `等待用户补充 ${skillName}`
          : `SOP任务执行完成 ${skillName}`))
      : (failed ? '任务执行失败' : '任务执行完成');
    return {
      id: `harness_frame_${frameId}`,
      kind: kind === 'sop' ? 'skill' : 'decision',
      text,
      detail: [
        `状态 ${status}`,
        stepId ? `步骤 ${stepId}` : '',
        actionCount === undefined ? '' : `执行 ${actionCount} 个动作`,
      ]
        .filter(Boolean)
        .join(' · '),
      state: failed ? 'failed' : (status === 'awaiting_user' ? 'running' : 'completed'),
      icon: failed ? 'loading' : 'execute',
    };
  }
  if (eventName === 'harness_action_created') {
    const action = typeof data.action === 'string' ? data.action : '';
    if (action === 'tool') {
      return {
        id: `harness_action_${frameId}_${iteration || 'current'}`,
        kind: 'tool',
        text: toolName ? `调用能力 ${toolName}` : '调用能力',
        detail: iteration ? `第 ${iteration} 个动作` : undefined,
        state: 'running',
        icon: 'tool',
      };
    }
    if (action === 'finish') {
      return {
        id: `harness_finish_${frameId}_${iteration || 'current'}`,
        kind: 'decision',
        text: '整理任务结果',
        detail: iteration ? `第 ${iteration} 个动作` : undefined,
        state: 'completed',
        icon: 'advance',
      };
    }
    return null;
  }
  if (eventName === 'harness_action_model_retry') {
    // 上游超时/限流时的有界重试：让「卡住 90 秒」变成一句可见的进度说明，
    // 而不是让用户以为对话已经死掉。
    const attempt = typeof data.attempt === 'number' ? data.attempt : undefined;
    const maxAttempts = typeof data.max_attempts === 'number' ? data.max_attempts : undefined;
    const code = typeof data.code === 'string' ? data.code : '';
    const timedOut = code === 'MODEL_TIMEOUT';
    return {
      id: `harness_model_retry_${frameId}_${iteration || 'current'}`,
      kind: 'thinking',
      text: timedOut ? '模型调用超时，正在重试' : '模型暂时不可用，正在重试',
      detail: [
        attempt === undefined ? '' : `第 ${attempt} 次尝试`,
        maxAttempts === undefined ? '' : `最多 ${maxAttempts} 次`,
        code,
      ].filter(Boolean).join(' · ') || undefined,
      state: 'running',
      icon: 'loading',
    };
  }
  if (eventName === 'harness_mcp_app_view') {
    const mcpApp = isPlainRecord(data.mcp_app)
      ? data.mcp_app as TraceLine['mcpApp']
      : undefined;
    if (!mcpApp) return null;
    const appToolName = typeof data.tool_name === 'string' ? data.tool_name : mcpApp.tool_name;
    return {
      id: `harness_mcp_app_${frameId}_${appToolName || 'view'}`,
      kind: 'tool',
      text: appToolName ? `展示 MCP App ${appToolName}` : '展示 MCP App',
      detail: '隔离视图；加载失败时保留文本结果',
      mcpApp,
      state: 'completed',
      icon: 'tool',
    };
  }
  if (eventName === 'harness_tool_completed') {
    const success = data.success === true;
    const result = isPlainRecord(data.result) ? data.result : {};
    const mcpApp = isPlainRecord(result.mcp_app)
      ? result.mcp_app as TraceLine['mcpApp']
      : undefined;
    const error = isPlainRecord(data.error) ? data.error : {};
    const errorCode = typeof error.code === 'string' ? error.code : '';
    const errorMessage = typeof error.message === 'string' ? error.message : '';
    const errorHint = typeof error.hint === 'string' ? error.hint.trim() : '';
    const resultData = isPlainRecord(result.data) ? result.data : {};
    const command = commandResultTrace(
      `harness_action_${frameId}_${iteration || 'current'}`,
      toolName,
      success,
      resultData,
      errorCode,
      errorMessage,
      errorHint,
    );
    if (command) return command;
    const detail = [errorCode, errorMessage].filter(Boolean).join(' · ') || undefined;
    const output = formatTracePayload(data.result);
    return {
      id: `harness_action_${frameId}_${iteration || 'current'}`,
      kind: 'tool',
      text: toolName
        ? `${success ? '能力调用完成' : '能力调用失败'} ${toolName}`
        : success ? '能力调用完成' : '能力调用失败',
      detail,
      output: output || undefined,
      outputLanguage: output ? tracePayloadLanguage(output) : undefined,
      outputTitle: output ? '查看能力结果' : undefined,
      collapsible: Boolean(output),
      mcpApp,
      state: success ? 'completed' : 'failed',
      icon: 'tool',
    };
  }
  return null;
}

const COMMAND_OUTPUT_MAX_CHARS = 1_200;

function clipCommandOutput(value: string): string {
  if (value.length <= COMMAND_OUTPUT_MAX_CHARS) return value;
  const notice = `…（已截断，共 ${value.length} 字符）`;
  return [value.slice(0, COMMAND_OUTPUT_MAX_CHARS), notice].join('\n');
}

function commandOutputText(data: Record<string, unknown>): string {
  const stderr = typeof data.stderr === 'string' ? data.stderr.trim() : '';
  const stdout = typeof data.stdout === 'string' ? data.stdout.trim() : '';
  return [
    stderr ? `# stderr\n${clipCommandOutput(stderr)}` : '',
    stdout ? `# stdout\n${clipCommandOutput(stdout)}` : '',
  ].filter(Boolean).join('\n\n');
}

/**
 * exec_command / run_skill_script 的结果不按「能力调用失败 + 原始 JSON」渲染。
 *
 * 非零退出码是命令自己的语义输出：grep/find/ls 在「没有匹配 / 目标不存在」时就是
 * exit 1/2，而 stdout 往往仍然可用。此前这类结果会以红色失败行 + 整包结果 JSON
 * 出现在对话里（真实现场：一次 exit 2 的目录探测），既吓人又读不出有效信息。
 * 这里只给「退出码 + 输出摘要 + 下一步建议」，真失败（超时）才保留失败态。
 */
function commandResultTrace(
  lineId: string,
  toolName: string,
  success: boolean,
  data: Record<string, unknown>,
  errorCode: string,
  errorMessage: string,
  errorHint: string,
): TraceLine | null {
  const timedOut = data.timed_out === true;
  const exitCode = typeof data.exit_code === 'number' ? data.exit_code : undefined;
  if (!timedOut && exitCode === undefined) return null;
  const output = commandOutputText(data) || undefined;
  const subject = toolName ? ` ${toolName}` : '';
  const base = {
    id: lineId,
    kind: 'tool' as const,
    output,
    outputLanguage: output ? 'text' : undefined,
    outputTitle: output ? '查看命令输出' : undefined,
    collapsible: Boolean(output),
    icon: 'tool' as const,
  };
  if (timedOut) {
    const limit = typeof data.timeout_seconds === 'number' ? `上限 ${data.timeout_seconds} 秒` : '';
    const hint = errorHint || errorMessage;
    return {
      ...base,
      text: `命令执行超时${subject}`,
      detail: [errorCode || 'COMMAND_TIMEOUT', limit].filter(Boolean).join(' · ') || undefined,
      output: [hint ? `# 说明\n${hint}` : '', base.output || ''].filter(Boolean).join('\n\n') || undefined,
      outputTitle: base.output ? '查看命令输出' : '查看诊断说明',
      collapsible: true,
      state: 'failed',
    };
  }
  if (!success) {
    // hint 是给模型看的诊断依据（「exit 1 不代表命令失败」那套解释），
    // 动辄两三行。常驻在 detail 里会把轨迹刷成一大段说明文字，真正要看的
    // 退出码反而被淹没。这里 detail 只留一句可操作结论，完整 hint 与
    // stderr 一起收进可折叠输出，需要时再展开。
    const hint = errorHint || errorMessage;
    return {
      ...base,
      text: `命令返回非零退出码（exit ${exitCode}）${subject}`,
      detail: '查看输出定位原因',
      output: [hint ? `# 说明\n${hint}` : '', base.output || ''].filter(Boolean).join('\n\n') || undefined,
      outputTitle: base.output ? '查看命令输出' : '查看诊断说明',
      collapsible: true,
      // 非零退出码是命令的语义输出（grep/find/ls 未命中即非零），不是 Harness
      // 能力调用失败：保持可见但不染红，避免用户把正常探测读成系统报错。
      state: 'completed',
    };
  }
  return {
    ...base,
    text: `命令执行完成${subject}`,
    detail: `exit ${exitCode}`,
    state: 'completed',
  };
}


export function generalSkillTraceDetail(data: Record<string, unknown>, phase: string): string | undefined {
  const review = isPlainRecord(data.review) ? data.review : undefined;
  if (phase.startsWith('reflection_')) {
    return [
      typeof review?.reason === 'string' ? review.reason : '',
      typeof review?.repair_hint === 'string' ? review.repair_hint : '',
    ]
      .filter(Boolean)
      .join(' · ') || undefined;
  }
  const detail = typeof data.rationale === 'string'
    ? data.rationale
    : typeof data.text === 'string'
      ? data.text
      : undefined;
  return detail?.trim() || undefined;
}

export function generalSkillTraceOutput(data: Record<string, unknown>, phase: string, accumulatedText?: string): {
  output?: string;
  language?: string;
  title?: string;
} {
  if (phase === 'stdout_chunk') {
    const output = formatTracePayload(accumulatedText || data.stdout_preview || data.text);
    return output ? { output, language: tracePayloadLanguage(output), title: '查看运行输出' } : {};
  }
  if (phase === 'stderr_chunk') {
    const output = formatTracePayload(accumulatedText || data.stderr_preview || data.text);
    return output ? { output, language: tracePayloadLanguage(output), title: '查看错误输出' } : {};
  }
  if (phase === 'code_finished' || phase === 'code_timeout') {
    const result: Record<string, unknown> = {};
    if ('return_code' in data) result.return_code = data.return_code;
    if ('structured_result' in data) result.structured_result = data.structured_result;
    if (typeof data.stdout_preview === 'string' && data.stdout_preview.trim()) result.stdout = data.stdout_preview;
    if (typeof data.stderr_preview === 'string' && data.stderr_preview.trim()) result.stderr = data.stderr_preview;
    const output = Object.keys(result).length > 0
      ? formatTracePayload(result)
      : formatTracePayload(data.stdout_preview || data.stderr_preview || data.text);
    return output ? { output, language: tracePayloadLanguage(output), title: phase === 'code_timeout' ? '查看超时结果' : '查看执行结果' } : {};
  }
  if (phase.startsWith('reflection_')) {
    const result: Record<string, unknown> = {};
    if ('structured_result' in data) result.structured_result = data.structured_result;
    if ('review' in data) result.review = data.review;
    if (typeof data.stdout_preview === 'string' && data.stdout_preview.trim()) result.stdout = data.stdout_preview;
    if (typeof data.stderr_preview === 'string' && data.stderr_preview.trim()) result.stderr = data.stderr_preview;
    const output = Object.keys(result).length > 0 ? formatTracePayload(result) : '';
    return output ? { output, language: tracePayloadLanguage(output), title: '查看校验详情' } : {};
  }
  return {};
}

export function traceLineAllowed(line: TraceLine, config: UIConfigRead): boolean {
  if (line.state === 'failed') return true;
  if (line.kind === 'thinking' || line.kind === 'decision') return config.show_thinking_trace;
  if (line.kind === 'code') return config.show_thinking_trace;
  if (line.kind === 'skill') return config.show_skill_trace;
  if (line.kind === 'tool') return config.show_tool_trace;
  /**
   * `knowledge` 是「读取知识库 / 检索 FAQ」这类步骤，归在工具调用档。
   *
   * 这一条曾经缺失，落到最后的 `return true` —— 于是三个开关全关也照样放行，
   * 用户关掉调用明细后仍能看到「读取知识库 命中 3 篇」。凡是新增一个 kind，
   * 必须在这里显式表态，不允许靠兜底默认通过。
   */
  if (line.kind === 'knowledge') return config.show_tool_trace;
  return true;
}

/**
 * 是否隐藏对话里的「知识来源」引用卡片。
 *
 * 两个来源任一成立就隐藏：① 分享访客（来源指向站内知识库，对外不可见）；
 * ② 超级管理员在租户配置里关掉了 `show_knowledge_citations`。
 *
 * 只在**显式为 false** 时隐藏 —— 接口没返回、返回结构异常、老版本后端不带这个字段时
 * 都退回「展示」，避免配置读取失败把来源卡片静默吞掉。
 */
export function knowledgeCitationsHidden(options: {
  shareMode?: boolean;
  showKnowledgeCitations?: boolean;
}): boolean {
  if (options.shareMode) return true;
  return options.showKnowledgeCitations === false;
}

/**
 * 输入框上方「正在使用免费模型」的提示文案，空串表示不展示。
 *
 * 分享访客一律不展示：分享链接里的模型在创建分享时就已锁定（后端在对话链路
 * 强制注入分享人的模型），访客既没有自己的模型也不需要，提示只会让人以为
 * 自己的额度被扣。
 */
export function freeModelNotice(options: {
  shareMode?: boolean;
  freeModelEnabled?: boolean;
  hasOwnModel?: boolean;
  agentName?: string;
  remaining?: number | null;
}): string {
  if (options.shareMode) return '';
  if (!options.freeModelEnabled || options.hasOwnModel) return '';
  const agentName = options.agentName || '该员工';
  const remaining = typeof options.remaining === 'number'
    ? `，今日剩余 ${options.remaining} 问`
    : '';
  return `你还没有自己的模型，发送后将使用「${agentName}」的免费模型（每人每天 20 问${remaining}）。`;
}

export function traceSummary(trace: TurnTrace, lines: TraceLine[]): { text: string; state: TraceLine['state'] } {
  if (trace.completedAt) {
    if (lines.some((line) => line.state === 'failed')) {
      return { text: '执行遇到问题', state: 'failed' };
    }
    return { text: '执行记录', state: 'completed' };
  }
  if (lines.some((line) => line.state === 'running')) {
    return { text: '执行记录', state: 'running' };
  }
  if (lines.some((line) => line.state === 'failed')) {
    return { text: '执行遇到问题', state: 'failed' };
  }
  return { text: '执行记录', state: 'completed' };
}

/**
 * 调用明细被租户关掉时（`show_skill_trace / show_tool_trace / show_thinking_trace`
 * 全关），等待回复期间只能给一句**阶段**文案。
 *
 * 为什么需要它：明细关掉后 `traceLineAllowed` 把每一行都过滤成空，
 * 气泡里就只剩一个计时器在转 —— 用户不知道它在分析、检索还是已经在写答案。
 * 之前的兜底是「既然过滤完是空的，就把原始行再塞回去」，那等于把配置绕过了，
 * 关掉明细的租户照样看到「调用工具 knowledge_search」。
 *
 * 所以这里只读**行类型**推阶段，不读 `text / detail`：阶段名可以透出，
 * 具体调了哪个技能 / 哪个工具不能透出。
 */
export function pendingTraceLabel(lines: TraceLine[]): string {
  const running = [...lines].reverse().find((line) => line.state === 'running' && !line.placeholder);
  if (!running) return '回复中';
  if (running.kind === 'thinking' || running.kind === 'decision') return '分析中';
  if (running.kind === 'skill' || running.kind === 'code') return '执行中';
  if (running.kind === 'tool' || running.kind === 'knowledge') return '检索中';
  return '回复中';
}

export function traceDetails(lines: TraceLine[]): TraceLine[] {
  const details = lines.filter((line) => {
    if (line.placeholder) return false;
    if (line.kind === 'thinking' && line.state !== 'failed') return false;
    return true;
  });
  return details.length > 0
    ? details
    : lines.filter((line) => !line.placeholder && (line.kind !== 'thinking' || line.state === 'failed'));
}

export function canRateMessage(item: ChatMessage): boolean {
  return (
    item.role === 'assistant'
    && !item.isStreaming
    && !item.isError
    // 开场白是员工自己主动说的一句问候，不是对提问的回答；给它挂点赞/点踩
    // 等于在问「这句寒暄答得好不好」，既没有语义也会污染反馈数据。
    && item.metadata?.greeting !== true
    && !item.id.startsWith('__')
    && !item.id.startsWith('text_')
    && !item.id.startsWith('error_')
  );
}

export function stripTrailingCitationSummary(content: string): string {
  const citationHeading = '(?:参考来源|参考资料|引用来源|资料来源)';
  const labelFooter = new RegExp(
    `(?:^|\\n)\\s*${citationHeading}\\s*[:：]\\s*(?:\\[\\d+\\]\\s*)+\\s*$`,
    'u',
  );
  const citationSection = new RegExp(
    `(?:^|\\n)\\s{0,3}(?:#{1,6}\\s*)?${citationHeading}\\s*[:：]?\\s*`
      + `(?:\\n\\s*(?:[-*+]\\s+|\\d+[.)]\\s+)?\\[\\d+\\][^\\n]*)+\\s*$`,
    'u',
  );

  let stripped = content.trimEnd();
  let previous = '';
  while (stripped !== previous) {
    previous = stripped;
    stripped = stripped.replace(labelFooter, '').trimEnd();
    stripped = stripped.replace(citationSection, '').trimEnd();
  }
  return stripped;
}

/**
 * 去掉正文里的数字引用编号（`[1]`、`[12]`、`[1][2]`）。
 *
 * 只在「隐藏知识来源」时使用：来源卡片不展示了，正文里孤零零的 `[1]` 就成了
 * 指向不存在内容的悬空编号。代码块 / 行内代码里的 `[1]` 是数组下标或示例，
 * 不能动；`[1](url)` 是 markdown 链接、`[1]: url` 是链接定义，也要保留。
 */
export function stripCitationMarkers(content: string): string {
  if (!content || !content.includes('[')) return content;
  // split 带捕获组时，奇偶下标正好区分「代码段」与「正文段」。
  const segments = content.split(/(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/);
  return segments
    .map((segment, index) => (index % 2 === 1 ? segment : stripInlineCitationMarkers(segment)))
    .join('');
}

const CITATION_MARKER_INLINE_PATTERN = /[ \t]*\[(\d{1,3})\](?![(:])/g;

function stripInlineCitationMarkers(text: string): string {
  if (!text.includes('[')) return text;
  return text
    .split('\n')
    .map((line) => {
      if (!line.includes('[')) return line;
      const next = line.replace(CITATION_MARKER_INLINE_PATTERN, '');
      // 只在真的删过标记的行上收尾空白，避免误伤 markdown 的硬换行缩进。
      return next === line ? line : next.replace(/[ \t]+$/, '');
    })
    .join('\n');
}

/**
 * 助手消息的可见正文：先去尾部「参考来源」清单，隐藏来源时再去掉正文编号。
 *
 * 顺序不能反 —— 先删 `[n]` 会让 `参考资料：[1] [2]` 变成只剩标题的残留行。
 */
export function messageVisibleContent(
  content: string,
  options: { hideCitations?: boolean } = {},
): string {
  const stripped = stripTrailingCitationSummary(content);
  return options.hideCitations ? stripCitationMarkers(stripped) : stripped;
}

function citationLabelsInContent(content: string): Set<number> {
  const labels = new Set<number>();
  content.replace(/\[(\d+)\]/g, (_match, value: string) => {
    const label = Number(value);
    if (Number.isInteger(label) && label >= 1) {
      labels.add(label);
    }
    return _match;
  });
  return labels;
}

function citationLabelNumber(citation: KnowledgeCitation, fallback: number): number {
  const labelText = citation.label || citation.id;
  const match = String(labelText || '').match(/\[(\d+)\]/);
  if (match) {
    const label = Number(match[1]);
    if (Number.isInteger(label) && label >= 1) {
      return label;
    }
  }
  return fallback;
}

/**
 * 展示分组键：同一文档同一位置的多段证据只占一张卡片。
 *
 * 必须带上文档维度——只比标题会把不同 PDF 里同名的「第 3 页」并成一条，
 * 卡片编号就会和正文里的 [n] 对不上。后端已给出 display_key；历史消息没有
 * 这个字段，回退到本地推导。
 */
function citationGroupKey(citation: KnowledgeCitation): string {
  const displayKey = typeof citation.display_key === 'string' ? citation.display_key.trim() : '';
  if (displayKey) return `display:${displayKey}`;
  const document = (citation.document_id || citation.source_path || '').trim();
  const section = (citation.section_path || citation.title || '').trim();
  const raw = document && section
    ? `${document}#${section}`
    : document
      || section
      || citation.concept_id
      || citation.summary
      || citation.excerpt
      || citation.id
      || '';
  return `local:${normalizeMessageText(raw).toLowerCase()}`;
}

function firstCitationLabelNumber(citation: KnowledgeCitation, fallback: number): number {
  const candidates = citation.labels?.length ? citation.labels : [citation.label || citation.id];
  for (const label of candidates) {
    const match = String(label || '').match(/\[(\d+)\]/);
    if (match) {
      const value = Number(match[1]);
      if (Number.isInteger(value) && value >= 1) return value;
    }
  }
  return fallback;
}

export function knowledgeCitations(item: ChatMessage, content: string): KnowledgeCitation[] {
  const citations = item.metadata?.knowledge_citations;
  if (!Array.isArray(citations)) return [];
  const usedLabels = citationLabelsInContent(content);

  const candidates: Array<{ citation: KnowledgeCitation; labelNumber: number }> = [];
  citations.forEach((citation, index) => {
    if (!citation || !citation.id) return;
    const labelNumber = citationLabelNumber(citation, index + 1);
    if (usedLabels.size > 0 && !usedLabels.has(labelNumber)) return;
    candidates.push({ citation: { ...citation, label: `[${labelNumber}]` }, labelNumber });
  });

  // The same source document is often retrieved as several chunks. Collapse
  // citations that resolve to the same display identity into a single card so
  // the chip list does not repeat one document for every retrieved chunk. The
  // individual passages are preserved in `mergedChunks` for the detail dialog.
  const groups = new Map<string, Array<{ citation: KnowledgeCitation; labelNumber: number }>>();
  for (const entry of candidates) {
    const key = citationGroupKey(entry.citation);
    if (!key) continue;
    const group = groups.get(key);
    if (group) group.push(entry);
    else groups.set(key, [entry]);
  }

  const merged: KnowledgeCitation[] = [];
  for (const group of groups.values()) {
    group.sort((a, b) => a.labelNumber - b.labelNumber);
    const representative = group[0].citation;
    // 卡片必须把组内**全部**编号列出来：正文里的 [3] 若被折叠掉，
    // 用户就会觉得「有 1、2、4 却没有 3」。
    const labels = group.map((entry) => `[${entry.labelNumber}]`);
    const chunkIds = group
      .map((entry) => String((entry.citation as KnowledgeCitation).chunk_id || '').trim())
      .filter(Boolean);
    const mergedChunks = group
      .map((entry) => ({
        label: `[${entry.labelNumber}]`,
        title: entry.citation.title,
        section_path: entry.citation.section_path,
        source_path: entry.citation.source_path,
        excerpt: entry.citation.content || entry.citation.excerpt,
        summary: entry.citation.summary,
      }))
      // Collapse passages that resolve to the same text so a document split
      // into identical chunks only renders one copy of the content.
      .filter((chunk, index, arr) => {
        const text = normalizeMessageText(String(chunk.excerpt || chunk.summary || '')).toLowerCase();
        if (!text) return true;
        return arr.findIndex(
          (other) => normalizeMessageText(String(other.excerpt || other.summary || '')).toLowerCase() === text,
        ) === index;
      });
    merged.push({
      ...representative,
      labels,
      // The badge shows the number of *distinct* passages the user will see
      // after deduplication, not the raw chunk count. This matches the detail
      // dialog and avoids the confusion of "×4" with only 1 unique passage.
      mergedCount: mergedChunks.length,
      chunkIds: chunkIds.length ? chunkIds : undefined,
      mergedChunks: group.length > 1 ? mergedChunks : undefined,
    });
  }

  const sorted = merged.sort((a, b) => (
    firstCitationLabelNumber(a, 0) - firstCitationLabelNumber(b, 0)
  ));

  if (usedLabels.size > 0) return sorted;
  // 正文里没有任何 [n] 时编号并不指向具体位置，纯粹是列表序号：此时按合并后的
  // 卡片顺序重排成连续的 1..N，否则合并留下的空号会让用户以为丢了引用。
  return sorted.map((citation, index) => ({
    ...citation,
    label: `[${index + 1}]`,
    labels: [`[${index + 1}]`],
  }));
}

/**
 * 表单取值 → 人可读的一行文字。
 *
 * 表单提交仍然要往会话里落一条**用户消息**（历史回放、多渠道一致），但那条
 * 消息不能把 JSON 直接甩给用户看。这里按字段顺序拼「标签：值」，结构化取值
 * 另经 ``slot_submission`` 传给后端做确定性写槽。
 */
export function slotSubmissionText(
  form: A2UIForm,
  values: Record<string, unknown>,
): string {
  const parts: string[] = [];
  for (const field of form.fields) {
    const value = values[field.name];
    if (value === undefined || value === null || value === '') continue;
    const label = field.label || field.name;
    if (typeof value === 'boolean') {
      parts.push(`${label}：${value ? '是' : '否'}`);
      continue;
    }
    parts.push(`${label}：${String(value)}`);
  }
  return parts.length > 0 ? parts.join('；') : '（已提交表单）';
}

/**
 * 消息里的**一块 UI** 的统一解析入口（场景 v3 分发重构的核心）。
 *
 * ## 这个函数统一的是「解析 + 分发 + 降级」，不是「位置」
 *
 * 重构前，一条助手消息里的 UI 由 7 处散落的 if 分支分别决定：
 * `MessageBubble` 的 `suggested_actions` / `dispatch` / `team_progress` /
 * `harness_artifacts` / `knowledge_citations` / `slotForm`，加上
 * `chatHelpers` 的 `scheduled_task_draft` 与 `a2ui`。同一个概念（「这条消息要
 * 画一块 UI」）被七个地方各判一次，于是：
 * - 加一种新块（比如场景 module 的结果卡）要改七处；
 * - 其中任意一处判错，界面上就是「少了一块」且没有任何报错；
 * - 「块为空时整条消息要不要丢弃」这个判断也散在 `MessageList` 里。
 *
 * 现在统一成：**一条消息 → 一个有序的块数组**。渲染方只做一件事 ——
 * 按 `kind` 决定把它放在哪个挂载位。
 *
 * ⚠️ **挂载位（位置）不由这个函数决定**，而且**同一类块的位置不许在重构中改变**：
 *
 * | 挂载位 | 位置 | 块 |
 * |---|---|---|
 * | A | 气泡头部 | `dispatch`（由 X 回答） |
 * | B | 正文内状态行 | `team_progress` |
 * | C | 正文下方 | `harness_artifacts` / `knowledge_citations` |
 * | D | 尾部 | 场景块 / `slot_form` / `scheduled_task_draft` / `suggested_actions` |
 *
 * 把 `citations` 挪进尾列看起来更整齐，但那会改掉现有视觉 —— 这不是重构的目标。
 *
 * ## 降级规则（也是统一的）
 *
 * - `metadata.ui_blocks` 是后端 v3 通道（`SceneUiBlock.to_dict()` 的形状）；
 * - 其余 6 个 legacy 键合成的块**一定没有 `module_key`** —— 也就是说它们
 *   永远走框架内置渲染器，不会被误当成 scene module；
 * - 任何一块解析失败就**跳过这块**（不是丢掉整条消息）：一条消息有 3 块，
 *   一块脏数据不该让另外两块消失。
 */
export function uiBlocksForMessage(
  item: ChatMessage,
  options: {
    hideKnowledgeCitations?: boolean;
    /** 已忽略的定时任务草案所属消息 id（与 `MessageList` 的 dismissedDraftMessageIds 同源）。 */
    dismissedDraftMessageIds?: string[];
    /**
     * 正文（已按 `hideKnowledgeCitations` 剥过编号）。
     *
     * 知识引用的编号与合并要读正文里的 `[n]`，而正文是渲染期才确定的 ——
     * 所以由调用方传进来，而不是让这个函数自己再算一遍（算两遍必然有一遍口径不同）。
     */
    visibleContent?: string;
  } = {},
): A2UIBlock[] {
  if (item.role !== 'assistant') return [];
  const blocks: A2UIBlock[] = [];

  // ---- ① 场景块（后端 v3 通道）。顺序即渲染顺序（后端逐帧累加）。 ----
  const rawBlocks = item.metadata?.ui_blocks;
  if (Array.isArray(rawBlocks)) {
    for (const raw of rawBlocks) {
      if (!isPlainRecord(raw)) continue;
      const kind = typeof raw.kind === 'string' ? raw.kind : '';
      if (!kind) continue;
      blocks.push({
        ...raw,
        kind,
        data: isPlainRecord(raw.data) ? raw.data : {},
        module_key: typeof raw.module_key === 'string' ? raw.module_key : '',
        module_version: typeof raw.module_version === 'number' ? raw.module_version : undefined,
        fallback_text: typeof raw.fallback_text === 'string' ? raw.fallback_text : '',
      });
    }
  }

  // ---- ② dispatch：这条答案是哪位同事答的（内容由 MessageList 做同轮去重后传入） ----
  // 去重逻辑留在 MessageList：它需要看整轮（alias 映射），这个函数只看单条消息。

  // ---- ③ team_progress：多智能体协作的实时状态行 ----
  const progress = item.metadata?.team_progress;
  if (isPlainRecord(progress)) {
    const phase = typeof progress.phase === 'string' ? progress.phase : '';
    const statusText = typeof progress.status_text === 'string'
      ? progress.status_text.trim()
      : '';
    // 只认 collecting / synthesizing：其它 phase 是历史脏值，画出来会是空状态行。
    if (statusText && (phase === 'collecting' || phase === 'synthesizing')) {
      blocks.push({ kind: 'team_progress', data: { phase, statusText } });
    }
  }

  // ---- ④ harness 产物下载 ----
  const artifacts = harnessWorkspaceArtifacts(item);
  if (artifacts.length > 0) {
    blocks.push({ kind: 'harness_artifacts', data: { artifacts } });
  }

  // ---- ⑤ 知识引用（正文里的 [n] 用来编号，所以这里要传 visibleContent） ----
  if (!options.hideKnowledgeCitations) {
    // 正文由调用方在算完 `visibleContent` 后决定；这里只判断「有没有引用数据」，
    // 真正的编号/合并由 `knowledgeCitations(item, content)` 在渲染处完成
    // （它需要正文里的 [n]，那是渲染期才知道的）。
    const rawCitations = item.metadata?.knowledge_citations;
    if (Array.isArray(rawCitations) && rawCitations.length > 0) {
      const resolved = typeof options.visibleContent === 'string'
        ? knowledgeCitations(item, options.visibleContent)
        : [];
      // 正文剥掉 [n] 后（`hideCitations` 或模型没写编号）解析结果可能为空 ——
      // 此时不要挂一块只有标题、没有条目的空壳。
      if (resolved.length > 0) {
        blocks.push({ kind: 'knowledge_citations', data: { citations: resolved } });
      }
    }
  }

  // ---- ⑥ legacy a2ui 表单 ----
  // 与 `ui_blocks` 双写期：如果 v3 通道已经给了 `form` 块，就不再合成 legacy 的
  // `slot_form` 块 —— 否则同一张表单会被画两遍（一份能提交、一份提交到旧通道）。
  const hasSceneForm = blocks.some((block) => block.kind === 'form');
  if (!hasSceneForm) {
    const form = a2uiFormForMessage(item);
    if (form) {
      blocks.push({
        kind: 'slot_form',
        data: { form },
        fallback_text: form.title || '请补充以下信息',
      });
    }
  }

  // ---- ⑦ 定时任务草案 ----
  // 用户点过「忽略」的草案不再出现（判定在 UI 侧，所以由调用方传进来）。
  const dismissed = options.dismissedDraftMessageIds ?? [];
  if (!dismissed.includes(item.id)) {
    const draft = scheduledDraftForMessage(item);
    if (draft) {
      blocks.push({
        kind: 'scheduled_task_draft',
        data: { draft },
        fallback_text: draft.title || '定时任务草案',
      });
    }
  }

  // ---- ⑧ 可点动作（「转人工」等） ----
  const actions = suggestedActionsOf(item);
  if (actions.length > 0) {
    blocks.push({ kind: 'suggested_actions', data: { actions } });
  }

  return blocks;
}

/**
 * 消息尾部的「可点动作」解析（`metadata.suggested_actions`）。
 *
 * 判定在后端落库时做过一次，这里只做形状收窄 —— metadata 是 index-signature，
 * 直接渲染可能拿到脏数据。
 */
export function suggestedActionsOf(item: ChatMessage): SuggestedMessageAction[] {
  if (item.role !== 'assistant') return [];
  const raw = item.metadata?.suggested_actions;
  if (!Array.isArray(raw)) return [];
  return raw.filter((row): row is SuggestedMessageAction => {
    if (!row || typeof row !== 'object') return false;
    const action = row as { label?: unknown; text?: unknown };
    return typeof action.label === 'string' && Boolean(action.label) && typeof action.text === 'string';
  });
}

export function a2uiFormForMessage(item: ChatMessage): A2UIForm | null {
  return parseA2UIForm(item.metadata?.a2ui);
}

/**
 * 把「表单描述」解析成可渲染的 `A2UIForm`。
 *
 * 抽出来是因为它有两个消费方，而**两边必须是同一份解析**：
 * - `a2uiFormForMessage()` 读 legacy 通道 `metadata.a2ui`；
 * - 场景 v3 的 `form` block（`data` 是 `build_slot_form()` 的输出，与 `metadata.a2ui`
 *   同形）在灰度期可能没有 `module_key`，此时 `SceneBlockList` 要按 kind 落回
 *   `SlotFormCard`，`MessageBubble` 的 `renderForm` 也走这条路径。
 *
 * 写两份解析会漂：一份容忍未知控件类型，另一份不容忍，同一条数据在两个入口
 * 一个能填一个不能填。
 */
export function parseA2UIForm(payload: unknown): A2UIForm | null {
  const form = payload;
  // ⚠️ 这一行收窄**不能删**（PRD §16.1 第 17 条已改判为「保留」）。
  //
  // 它是 legacy 通道的准入条件：`metadata.a2ui` 这个老键里可能躺着任何脏数据。
  // `A2UIForm.kind` 已放宽成 `string`（为了容纳 v3 的多种块），所以这个比较
  // 现在看起来「多余」—— 其实两件事无关：
  //   · 放宽类型 = 允许出现未知 kind 而不报类型错；
  //   · 这行收窄 = 未知 kind 一律不渲染。
  //
  // 删掉它不会让现有用例变红（`chatHelpers.test.ts` 那两条 kind 非法的用例
  // `fields` 都是空的，下一行 `fields.length === 0` 照样 return null），
  // 但「kind 非法 + fields 合法」这种脏数据会被渲染成一张能填、能提交、
  // 后端认不出 kind 的表单 —— 用户填完提交，后端静默丢弃或 422，前端全程无异常。
  // `chatHelpers.test.ts` 里有一条专门锁它的用例（kind 非法 + fields 合法 → null）。
  if (!isPlainRecord(form) || form.kind !== 'slot_form') return null;
  if (!Array.isArray(form.fields) || form.fields.length === 0) return null;
  const fields: A2UIField[] = [];
  for (const raw of form.fields) {
    if (!isPlainRecord(raw)) return null;
    if (typeof raw.name !== 'string' || typeof raw.label !== 'string') return null;
    const type = typeof raw.type === 'string' && A2UI_FIELD_TYPES.has(raw.type)
      ? (raw.type as A2UIFieldType)
      : 'text';
    const options = Array.isArray(raw.options)
      ? raw.options
        .filter((option) => isPlainRecord(option) && typeof option.label === 'string' && option.value !== undefined)
        .map((option) => ({ value: option.value as A2UIFieldOption['value'], label: option.label as string }))
      : [];
    fields.push({
      name: raw.name,
      label: raw.label,
      type,
      required: raw.required !== false,
      placeholder: typeof raw.placeholder === 'string' ? raw.placeholder : undefined,
      options: options.length > 0 ? options : undefined,
    });
  }
  return {
    kind: 'slot_form',
    skill_id: typeof form.skill_id === 'string' ? form.skill_id : undefined,
    step_id: typeof form.step_id === 'string' ? form.step_id : undefined,
    step_name: typeof form.step_name === 'string' ? form.step_name : undefined,
    title: typeof form.title === 'string' ? form.title : undefined,
    submit_label: typeof form.submit_label === 'string' ? form.submit_label : undefined,
    fields,
  };
}

export function scheduledDraftForMessage(item: ChatMessage): ScheduledTaskDraftRead | null {
  const draft = item.metadata?.scheduled_task_draft;
  if (!isPlainRecord(draft) || draft.should_create === false) return null;
  if (typeof draft.title !== 'string' || typeof draft.prompt !== 'string' || typeof draft.agent_id !== 'string') {
    return null;
  }
  return draft as unknown as ScheduledTaskDraftRead;
}

export function createdScheduledTaskForMessage(item: ChatMessage): ScheduledTaskRead | undefined {
  const task = item.metadata?.scheduled_task_created;
  if (!isPlainRecord(task)) return undefined;
  if (typeof task.id !== 'string' || typeof task.title !== 'string' || typeof task.prompt !== 'string') {
    return undefined;
  }
  return task as unknown as ScheduledTaskRead;
}

export function isScheduledTaskPrompt(item: ChatMessage): boolean {
  return item.role === 'user' && item.metadata?.interaction_mode === 'scheduled_task';
}

export function citationKindLabel(citation: KnowledgeCitation): string {
  if (citation.kind === 'concept') return '知识图谱';
  if (citation.kind === 'okf') return '知识图谱引用';
  return '引用来源';
}

export function citationDisplayTitle(citation: KnowledgeCitation): string {
  const raw = citation.title || citation.section_path || citation.source_path || citation.concept_id || '知识引用';
  return raw.trim() || '知识引用';
}

export function citationSourceLabel(citation: KnowledgeCitation): string {
  const raw = citation.source_path || '';
  if (!raw) return '';
  return raw.trim();
}

export function citationSectionLabel(citation: KnowledgeCitation): string {
  const raw = citation.section_path || citation.title || '';
  return raw.trim();
}

// ---------------------------------------------------------------------------
// Clipboard / pasted image helpers
// ---------------------------------------------------------------------------
const MAX_PASTED_REMOTE_IMAGES = 6;

type ClipboardImageItem = {
  types: readonly string[];
  getType: (type: string) => Promise<Blob>;
};

export function clipboardContainsComposerImage(clipboardData: DataTransfer): boolean {
  if (Array.from(clipboardData.files || []).some((file) => file.type.startsWith('image/'))) {
    return true;
  }
  if (Array.from(clipboardData.items || []).some((item) => item.kind === 'file' && item.type.startsWith('image/'))) {
    return true;
  }
  return extractImageSourceUrls(clipboardData.getData('text/html')).length > 0
    || extractImageSourceUrls(clipboardData.getData('text/plain')).length > 0;
}

export async function extractPastedComposerFiles(clipboardData: DataTransfer): Promise<File[]> {
  const files = extractPastedComposerFilesSync(clipboardData);
  const seen = new Set(files.map(pastedFileKey));

  const pushFile = (file: File | null | undefined) => {
    if (!file || file.size <= 0) return;
    const key = pastedFileKey(file);
    if (seen.has(key)) return;
    seen.add(key);
    files.push(file);
  };

  const imageSources = [
    ...extractImageSourceUrls(clipboardData.getData('text/html')),
    ...extractImageSourceUrls(clipboardData.getData('text/plain')),
  ].filter((source) => !isImageDataUrl(source));

  for (const [index, source] of imageSources.slice(0, MAX_PASTED_REMOTE_IMAGES).entries()) {
    pushFile(await imageSourceToFile(source, files.length + index));
  }

  if (files.length === 0) {
    const clipboardImages = await readClipboardImageItems();
    clipboardImages.forEach((file) => pushFile(file));
  }

  return files;
}

function extractPastedComposerFilesSync(clipboardData: DataTransfer): File[] {
  const files: File[] = [];
  const seen = new Set<string>();

  const pushFile = (file: File | null | undefined, index: number) => {
    if (!file || file.size <= 0) return;
    const normalized = normalizePastedFile(file, index);
    const key = pastedFileKey(normalized);
    if (seen.has(key)) return;
    seen.add(key);
    files.push(normalized);
  };

  Array.from(clipboardData.files || []).forEach((file, index) => pushFile(file, index));

  Array.from(clipboardData.items || []).forEach((item, index) => {
    if (item.kind !== 'file' || !item.type.startsWith('image/')) return;
    pushFile(item.getAsFile(), files.length + index);
  });

  const dataUrls = [
    ...extractImageDataUrls(clipboardData.getData('text/html')),
    ...extractImageDataUrls(clipboardData.getData('text/plain')),
  ];
  dataUrls.forEach((dataUrl, index) => pushFile(dataUrlToImageFile(dataUrl, index), files.length + index));

  return files;
}

function normalizePastedFile(file: File, index: number): File {
  const type = file.type || 'application/octet-stream';
  const hasUsefulName = Boolean(file.name && !/^image\.(png|jpe?g|gif|webp)$/i.test(file.name));
  if (hasUsefulName) return file;

  const filename = type.startsWith('image/')
    ? `pasted-image-${Date.now()}-${index + 1}.${imageExtension(type)}`
    : (file.name || `pasted-file-${Date.now()}-${index + 1}`);
  return new File([file], filename, { type, lastModified: file.lastModified || Date.now() });
}

function pastedFileKey(file: File): string {
  return `${file.type || 'application/octet-stream'}:${file.size}`;
}

function extractImageDataUrls(raw: string): string[] {
  return extractImageSourceUrls(raw).filter(isImageDataUrl);
}

function extractImageSourceUrls(raw: string): string[] {
  if (!raw) return [];
  const urls = new Set<string>();
  const text = raw.trim();
  if (isImageDataUrl(text) || isLikelyImageUrl(text)) {
    urls.add(text);
  }

  try {
    const document = new DOMParser().parseFromString(raw, 'text/html');
    Array.from(document.images).forEach((image) => {
      const src = image.getAttribute('src') || '';
      if (isSupportedPastedImageSource(src, true)) urls.add(src.trim());
    });
  } catch {
    // DOMParser is best-effort here; the regex below still catches inline image data.
  }

  const matches = raw.match(/data:image\/[a-z0-9.+-]+(?:;[a-z0-9.+-]+=[^,;]*)*;base64,[a-z0-9+/=\r\n]+/gi) || [];
  matches.forEach((url) => {
    if (isImageDataUrl(url)) urls.add(url);
  });
  const urlMatches = raw.match(/https?:\/\/[^\s"'<>]+/gi) || [];
  urlMatches.forEach((url) => {
    if (isLikelyImageUrl(url)) urls.add(url);
  });
  return Array.from(urls);
}

function isImageDataUrl(value: string): boolean {
  return /^data:image\/[a-z0-9.+-]+(?:;[^,]*)?,/i.test(value.trim());
}

function isSupportedPastedImageSource(value: string, fromImageElement = false): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  if (isImageDataUrl(trimmed)) return true;
  if (trimmed.startsWith('blob:')) return true;
  if (/^https?:\/\//i.test(trimmed)) return fromImageElement || isLikelyImageUrl(trimmed);
  if (trimmed.startsWith('//')) return fromImageElement || isLikelyImageUrl(`https:${trimmed}`);
  return false;
}

function isLikelyImageUrl(value: string): boolean {
  return /^https?:\/\/[^\s"'<>]+\.(?:png|jpe?g|gif|webp|bmp|svg|heic|tiff?)(?:[?#][^\s"'<>]*)?$/i.test(value.trim());
}

async function imageSourceToFile(source: string, index: number): Promise<File | null> {
  const normalized = normalizePastedImageSource(source);
  if (!normalized) return null;
  if (isImageDataUrl(normalized)) {
    return dataUrlToImageFile(normalized, index);
  }
  try {
    const response = await fetch(normalized);
    if (!response.ok) return null;
    const blob = await response.blob();
    if (!blob.type.startsWith('image/')) return null;
    return blobToPastedImageFile(blob, index, pastedImageNameFromUrl(normalized));
  } catch {
    return null;
  }
}

function normalizePastedImageSource(source: string): string | null {
  const trimmed = source.trim();
  if (!trimmed) return null;
  if (isImageDataUrl(trimmed) || trimmed.startsWith('blob:') || /^https?:\/\//i.test(trimmed)) return trimmed;
  if (trimmed.startsWith('//')) return `${window.location.protocol}${trimmed}`;
  return null;
}

function pastedImageNameFromUrl(source: string): string | undefined {
  try {
    const pathname = new URL(source, window.location.href).pathname;
    const name = decodeURIComponent(pathname.split('/').filter(Boolean).pop() || '');
    return isLikelyImageFilename(name) ? name : undefined;
  } catch {
    return undefined;
  }
}

function isLikelyImageFilename(value: string): boolean {
  return /\.(?:png|jpe?g|gif|webp|bmp|svg|heic|tiff?)$/i.test(value);
}

async function readClipboardImageItems(): Promise<File[]> {
  const clipboard = navigator.clipboard as (Clipboard & { read?: () => Promise<ClipboardImageItem[]> }) | undefined;
  if (!clipboard?.read) return [];
  try {
    const items = await clipboard.read();
    const files: File[] = [];
    for (const [index, item] of items.entries()) {
      const imageType = item.types.find((type) => type.startsWith('image/'));
      if (!imageType) continue;
      const blob = await item.getType(imageType);
      files.push(blobToPastedImageFile(blob, index));
    }
    return files;
  } catch {
    return [];
  }
}

function dataUrlToImageFile(dataUrl: string, index: number): File | null {
  const match = dataUrl.trim().match(/^data:(image\/[a-z0-9.+-]+)((?:;[^,]*)?),(.*)$/i);
  if (!match) return null;
  const type = match[1] || 'image/png';
  const meta = match[2] || '';
  const payload = match[3] || '';

  try {
    const bytes = meta.toLowerCase().includes(';base64')
      ? bytesFromBase64(payload)
      : new TextEncoder().encode(decodeURIComponent(payload));
    const buffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer;
    return new File([buffer], `pasted-image-${Date.now()}-${index + 1}.${imageExtension(type)}`, { type });
  } catch {
    return null;
  }
}

function blobToPastedImageFile(blob: Blob, index: number, filename?: string): File {
  const type = blob.type || 'image/png';
  return new File([blob], filename || `pasted-image-${Date.now()}-${index + 1}.${imageExtension(type)}`, {
    type,
    lastModified: Date.now(),
  });
}

function bytesFromBase64(payload: string): Uint8Array {
  const binary = window.atob(payload.replace(/\s/g, ''));
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

function imageExtension(contentType: string): string {
  const normalized = contentType.toLowerCase().split(';')[0];
  if (normalized === 'image/jpeg' || normalized === 'image/jpg') return 'jpg';
  if (normalized === 'image/png') return 'png';
  if (normalized === 'image/gif') return 'gif';
  if (normalized === 'image/webp') return 'webp';
  if (normalized === 'image/bmp') return 'bmp';
  if (normalized === 'image/svg+xml') return 'svg';
  if (normalized === 'image/heic') return 'heic';
  if (normalized === 'image/tiff') return 'tiff';
  return 'png';
}

// ---------------------------------------------------------------------------
// Attachments
// ---------------------------------------------------------------------------
export function toRequestAttachment(attachment: ComposerAttachment): ChatAttachmentRead {
  const { uploadStatus: _uploadStatus, uploadKey: _uploadKey, ...rest } = attachment;
  return rest;
}

export function messageAttachments(messageItem: ChatMessage): ChatAttachmentRead[] {
  const attachments = messageItem.metadata?.attachments;
  if (!Array.isArray(attachments)) return [];
  return attachments.filter(isChatAttachment);
}

export function harnessWorkspaceArtifacts(
  messageItem: ChatMessage,
): HarnessWorkspaceArtifact[] {
  const artifacts = messageItem.metadata?.harness_artifacts;
  if (!Array.isArray(artifacts)) return [];
  const seen = new Set<string>();
  const result: HarnessWorkspaceArtifact[] = [];
  artifacts.forEach((value) => {
    if (!value || typeof value !== 'object') return;
    const artifact = value as Partial<HarnessWorkspaceArtifact>;
    if (
      artifact.type !== 'workspace_file'
      || typeof artifact.task_frame_id !== 'string'
      || !artifact.task_frame_id.trim()
      || typeof artifact.path !== 'string'
      || !artifact.path.trim()
    ) {
      return;
    }
    const identity = `${artifact.task_frame_id}\u001f${artifact.path}`;
    if (seen.has(identity)) return;
    seen.add(identity);
    result.push({
      type: 'workspace_file',
      task_frame_id: artifact.task_frame_id,
      path: artifact.path,
      ...(typeof artifact.sandbox_path === 'string'
        ? { sandbox_path: artifact.sandbox_path }
        : {}),
      ...(typeof artifact.sha256 === 'string' ? { sha256: artifact.sha256 } : {}),
      ...(typeof artifact.size === 'number' && Number.isFinite(artifact.size)
        ? { size: artifact.size }
        : {}),
      ...(typeof artifact.display_name === 'string'
        ? { display_name: artifact.display_name }
        : {}),
      ...(typeof artifact.description === 'string'
        ? { description: artifact.description }
        : {}),
      ...(typeof artifact.content_type === 'string'
        ? { content_type: artifact.content_type }
        : {}),
      ...(typeof artifact.operation === 'string'
        ? { operation: artifact.operation }
        : {}),
      ...(typeof artifact.source === 'string'
        ? { source: artifact.source }
        : {}),
    });
  });
  return result;
}

function isChatAttachment(value: unknown): value is ChatAttachmentRead {
  if (!value || typeof value !== 'object') return false;
  const item = value as Partial<ChatAttachmentRead>;
  return typeof item.id === 'string' && typeof item.filename === 'string';
}

export function attachmentTypeLabel(attachment: ChatAttachmentRead): string {
  const size = formatAttachmentSize(attachment.size);
  const type = attachment.kind === 'pdf'
    ? 'PDF'
    : attachment.kind === 'image'
      ? '图片'
      : attachment.kind === 'text'
        ? '文本'
        : '文件';
  return `${type}${size ? ` · ${size}` : ''}`;
}

function formatAttachmentSize(size: number): string {
  if (!Number.isFinite(size) || size <= 0) return '';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(size < 10 * 1024 ? 1 : 0)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

// ---------------------------------------------------------------------------
// Scheduled task draft schedule helpers
// ---------------------------------------------------------------------------
export function formatDraftSchedule(draft: ScheduledTaskDraftRead): string {
  const schedule = draft.schedule || {};
  const scheduleType = normalizeDraftScheduleType(draft.schedule_type);
  if (scheduleType === 'weekly') {
    const weekdays = Array.isArray(schedule.weekdays)
      ? schedule.weekdays.map((item) => DRAFT_WEEKDAY_LABELS[Number(item)]).filter(Boolean).join('、')
      : '周一';
    return `每周 ${weekdays} ${schedule.time || '09:00'}`;
  }
  if (scheduleType === 'monthly') {
    return `每月 ${schedule.day_of_month || 1} 号 ${schedule.time || '09:00'}`;
  }
  if (scheduleType === 'once') {
    const value = String(schedule.run_at || '');
    const formatted = formatClientDateTime(value, '');
    return formatted
      ? `一次性 ${formatted}`
      : '一次性';
  }
  return `每天 ${schedule.time || '09:00'}`;
}

export function scheduleTypeLabel(type: ScheduledTaskDraftRead['schedule_type']): string {
  return DRAFT_SCHEDULE_TYPE_LABELS[normalizeDraftScheduleType(type)];
}

export function scheduleEditValue(draft: ScheduledTaskDraftRead): string {
  const schedule = draft.schedule || {};
  if (normalizeDraftScheduleType(draft.schedule_type) === 'once') return String(schedule.run_at || '');
  return String(schedule.time || '09:00');
}

export function scheduleFromEditValue(draft: ScheduledTaskDraftRead, value: string): Record<string, unknown> {
  if (normalizeDraftScheduleType(draft.schedule_type) === 'once') {
    return { ...(draft.schedule || {}), run_at: value };
  }
  return { ...(draft.schedule || {}), time: value };
}

export function draftScheduleForType(schedule: Record<string, unknown>, type: DraftScheduleType): Record<string, unknown> {
  const time = String(schedule.time || '09:00');
  if (type === 'once') {
    return { run_at: String(schedule.run_at || '') };
  }
  if (type === 'weekly') {
    return {
      time,
      weekdays: Array.isArray(schedule.weekdays) ? schedule.weekdays : [0],
    };
  }
  if (type === 'monthly') {
    return {
      time,
      day_of_month: schedule.day_of_month || 1,
    };
  }
  return { time };
}

export function normalizeDraftScheduleType(value: string): DraftScheduleType {
  const scheduleType = value as DraftScheduleType;
  return DRAFT_SCHEDULE_TYPES.has(scheduleType) ? scheduleType : 'daily';
}
