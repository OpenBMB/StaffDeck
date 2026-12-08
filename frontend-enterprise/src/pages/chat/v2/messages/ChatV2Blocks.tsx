import { useState } from 'react';

import { api } from '@/api/client';
import { getEnterpriseAuthSession } from '@/auth';
import StaffdeckIcon from '@/components/StaffdeckIcon';
import { notify } from '@/components/ui/app-toast';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogTitle,
} from '@/components/ui/dialog';
import type {
  ChatAttachmentRead,
  HarnessWorkspaceArtifact,
  KnowledgeCitation,
} from '@/types';

import { attachmentTypeLabel, citationDisplayTitle } from '../../chatHelpers';
import type { A2UIBlock } from '../../chatTypes';
import type { UseChatSession } from '../../useChatSession';
import HarnessArtifactDownloads from '../../components/HarnessArtifactDownloads';

/* --------------------------------------------------------------------------
   引用（设计稿 `.cite`）
   -------------------------------------------------------------------------- */

/**
 * v2 引用条：编号 chip + 来源标题。
 *
 * 编号与正文里的 `[n]` 一一对应（`knowledgeCitations()` 已经做过合并与重排）。
 * 编号本身是 `<sup>` 语义上的「上标」——正文里的 `[n]` 仍是纯文本（由现有
 * Markdown 渲染器输出，本任务不重写它），点击这里的 chip 才打开引用详情。
 */
export function ChatV2Citations({
  citations,
  onOpen,
}: {
  citations: KnowledgeCitation[];
  onOpen: (citation: KnowledgeCitation) => void;
}) {
  if (citations.length === 0) return null;
  const hasWeb = citations.some((citation) => citation.source_type === 'web');
  return (
    <div className="cv2-citations" aria-label={hasWeb ? '知识来源与互联网来源' : '知识引用'}>
      <div className="cv2-citations__head">
        <StaffdeckIcon name={hasWeb ? 'globe' : 'file'} size={13} />
        <span>{hasWeb ? '来源' : '知识来源'}</span>
        <span className="cv2-citations__count">{citations.length}</span>
      </div>
      <div className="cv2-citations__list">
        {citations.map((citation) => {
          const isWeb = citation.source_type === 'web' && Boolean(citation.url);
          const labels = citation.labels?.length
            ? citation.labels
            : [citation.label || citation.id];
          return (
            <button
              key={citation.id}
              type="button"
              className={`cv2-cite${isWeb ? ' is-web' : ''}`}
              title={isWeb ? citation.url : undefined}
              onClick={() => {
                if (isWeb && citation.url) {
                  window.open(citation.url, '_blank', 'noopener,noreferrer');
                  return;
                }
                onOpen(citation);
              }}
            >
              <sup className="cv2-cite__n" data-i18n-ignore>{labels.join('')}</sup>
              <span className="cv2-cite__title" data-i18n-ignore>
                {citationDisplayTitle(citation)}
              </span>
              {isWeb ? (
                <span className="cv2-cite__meta" data-i18n-ignore>{citation.site || '网页'}</span>
              ) : citation.mergedCount && citation.mergedCount > 1 ? (
                <span className="cv2-cite__meta" data-i18n-ignore>×{citation.mergedCount}</span>
              ) : null}
            </button>
          );
        })}
      </div>
    </div>
  );
}

/* --------------------------------------------------------------------------
   产物（设计稿 `.artifact`）
   -------------------------------------------------------------------------- */

/**
 * v2 产物块。
 *
 * 真实的下载/打包/图片预览能力**复用现有 `HarnessArtifactDownloads`**：
 * 那段逻辑要带租户与会话、走鉴权 blob、还要处理打包进度，重写一份既容易漂，
 * 也会把「要不要发请求」散进消息区。这里只做 v2 的间距容器；块内的
 * 「生成文件」卡头、文件胶囊与打包下载按钮都由现有组件负责。
 */
export function ChatV2Artifacts({
  artifacts,
  tenantId,
  sessionId,
}: {
  artifacts: HarnessWorkspaceArtifact[];
  tenantId: string;
  sessionId: string;
}) {
  if (artifacts.length === 0) return null;
  return (
    <section className="cv2-artifacts" aria-label="本轮产物">
      <HarnessArtifactDownloads
        artifacts={artifacts}
        tenantId={tenantId}
        sessionId={sessionId}
      />
    </section>
  );
}

/* --------------------------------------------------------------------------
   转人工（设计稿 `.handoff-card`）
   -------------------------------------------------------------------------- */

function readHandoffSlots(data: Record<string, unknown>): Array<[string, string]> {
  const context = data.context;
  if (!context || typeof context !== 'object' || Array.isArray(context)) return [];
  const slots = (context as Record<string, unknown>).slots;
  if (!slots || typeof slots !== 'object' || Array.isArray(slots)) return [];
  return Object.entries(slots as Record<string, unknown>)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => [key, typeof value === 'object' ? '' : String(value).trim()] as [string, string])
    .filter(([, value]) => Boolean(value));
}

function readChips(data: Record<string, unknown>): Array<{ label: string; text: string }> {
  if (!Array.isArray(data.chips)) return [];
  return data.chips
    .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object')
    .map((row) => ({
      label: typeof row.label === 'string' ? row.label.trim() : '',
      text: typeof row.send_text === 'string' ? row.send_text.trim() : '',
    }))
    .filter((row) => Boolean(row.label));
}

/**
 * v2 转人工卡。
 *
 * 数据来自后端 `handoff` 块（`target` / `summary` / `ticket_id` / `context.slots`）。
 * 它是「已转接、等同事回复」的**状态卡**，不是审批卡：卡里没有同意/拒绝，
 * 只有「去待回答处理」这个查看入口，以及场景自带的候选追问。
 */
export function ChatV2HandoffCard({
  block,
  chat,
}: {
  block: A2UIBlock;
  chat: UseChatSession;
}) {
  const data = block.data ?? {};
  const target = typeof data.target === 'string' && data.target.trim()
    ? data.target.trim()
    : '人工同事';
  const summary = (typeof data.summary === 'string' ? data.summary.trim() : '')
    || (typeof data.content === 'string' ? data.content.trim() : '')
    || (typeof block.fallback_text === 'string' ? block.fallback_text.trim() : '')
    || '已为你转接人工同事。';
  const ticketId = typeof data.ticket_id === 'string' ? data.ticket_id.trim() : '';
  const slots = readHandoffSlots(data);
  const chips = readChips(data);

  return (
    <section className="cv2-handoff" aria-label="转人工">
      <div className="cv2-handoff__head">
        <StaffdeckIcon name="branch" size={13} />
        <span>已转接人工</span>
      </div>
      <p className="cv2-handoff__text">{summary}</p>
      <div className="cv2-handoff__who">
        <StaffdeckIcon name="user" size={12} />
        <span>{`转给：${target}`}</span>
        {ticketId && <span className="cv2-handoff__ticket">工单 {ticketId.slice(0, 8)}</span>}
      </div>
      {slots.length > 0 && (
        <dl className="cv2-handoff__slots">
          {slots.map(([key, value]) => (
            <div className="cv2-handoff__slot" key={key}>
              <dt>{key}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
      <div className="cv2-handoff__foot">
        <button type="button" className="cv2-btn" onClick={() => chat.openHandoffInbox()}>
          去待回答处理
        </button>
        {chips.map((chip) => (
          <button
            key={chip.label}
            type="button"
            className="cv2-btn cv2-btn--ghost"
            onClick={() => chat.sendQuickText(chip.text || chip.label)}
          >
            {chip.label}
          </button>
        ))}
      </div>
    </section>
  );
}

/**
 * 「转人工」动作的 v2 设计。
 *
 * 后端 `suggested_actions` 只给 `{type:'handoff', label, text}`。旧实现把它和
 * 普通建议动作一样画成一颗小胶囊，用户不知道点下去会发生什么、会不会停住。
 * v2 把它单独提成一张浅暖色 action 卡：说明「转给人工、员工暂停、回复后继续」，
 * 再把真正触发发送的按钮放在右侧。仍然只调用 `sendQuickText`，不新增审批。
 */
export function ChatV2HandoffAction({
  action,
  chat,
}: {
  action: { label: string; text: string };
  chat: UseChatSession;
}) {
  return (
    <section className="cv2-handoff-action" aria-label="转人工">
      <span className="cv2-handoff-action__icon" aria-hidden="true">
        <StaffdeckIcon name="branch" size={14} />
      </span>
      <span className="cv2-handoff-action__copy">
        <strong>需要人工同事继续处理</strong>
        <span>转接后员工会暂停，人工回复后自动继续</span>
      </span>
      <button
        type="button"
        className="cv2-handoff-action__btn"
        onClick={() => chat.sendQuickText(action.text || action.label)}
      >
        {action.label || '转人工'}
        <StaffdeckIcon name="arrow" size={12} />
      </button>
    </section>
  );
}

/* --------------------------------------------------------------------------
   场景 text 块（无 module_key）
   -------------------------------------------------------------------------- */

/** `text` 块：正文 + 候选追问 chips（与 `SceneTextBlock` 同口径，换 v2 排版）。 */
export function ChatV2SceneText({ block, chat }: { block: A2UIBlock; chat: UseChatSession }) {
  const data = block.data ?? {};
  const content = (typeof data.content === 'string' ? data.content.trim() : '')
    || (typeof block.fallback_text === 'string' ? block.fallback_text.trim() : '');
  const chips = readChips(data);
  if (!content && chips.length === 0) return null;
  return (
    <div className="cv2-scene-text">
      {content && <p>{content}</p>}
      {chips.length > 0 && (
        <div className="cv2-actions">
          {chips.map((chip) => (
            <button
              key={chip.label}
              type="button"
              className="cv2-action"
              onClick={() => chat.sendQuickText(chip.text || chip.label)}
            >
              {chip.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/* --------------------------------------------------------------------------
   未支持的块：明确标注，不静默丢弃
   -------------------------------------------------------------------------- */

/**
 * 未知 / 无渲染器的块。
 *
 * 设计原则：**降级优先于消失**。后端上线了新 kind、而前端还是旧构建时，
 * 用户应当看到「这里有一块内容，暂时不能展示」+ 后端给的兜底文案，
 * 而不是一条突然变短的消息。
 */
export function ChatV2UnsupportedBlock({ block }: { block: A2UIBlock }) {
  const fallback = typeof block.fallback_text === 'string' ? block.fallback_text.trim() : '';
  return (
    <div className="cv2-unsupported" role="note">
      <StaffdeckIcon name="info" size={13} />
      <span>
        {`暂不支持展示的卡片类型：${block.kind || '未知'}`}
        {fallback ? `（${fallback}）` : ''}
      </span>
    </div>
  );
}

/* --------------------------------------------------------------------------
   用户附件
   -------------------------------------------------------------------------- */

/**
 * 当前会话/租户的兜底来源。
 *
 * 理想情况下由消息区把 `chat.activeConversationId` / `chat.tenantId` 直接传进来；
 * 本组件在未显式传参时从当前 URL 与登录态补齐，保证 v2 的真实页面也能下载附件。
 * 只读本地路由与 sessionStorage，不发额外请求。
 */
function sessionIdFromCurrentPath(): string | undefined {
  if (typeof window === 'undefined') return undefined;
  // /workspace/chat/draft/:agentId 是草稿，不是可下载附件的服务端会话。
  const match = window.location.pathname.match(/^\/workspace\/chat\/(?!draft(?:\/|$))([^/?#]+)\/?$/);
  if (!match) return undefined;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

export type ChatV2AttachmentsProps = {
  attachments: ChatAttachmentRead[];
  /** 会话 id：显式传入时优先于当前路由推断。 */
  sessionId?: string;
  /** 租户 id：显式传入时优先于登录态推断。 */
  tenantId?: string;
};

/**
 * v2 用户气泡内的附件。
 *
 * 图片走页面内大图弹窗（data: URL 不允许顶层导航），文件走既有鉴权下载接口
 * `/api/chat/sessions/{id}/attachments/{attachment_id}`。交互与旧版
 * `MessageAttachments` 等价；没有会话/租户上下文时降级成纯展示，不伪造可点按钮。
 */
export function ChatV2Attachments({
  attachments,
  sessionId,
  tenantId,
}: ChatV2AttachmentsProps) {
  const [previewImage, setPreviewImage] = useState<{ src: string; name: string } | null>(null);
  const [downloadingId, setDownloadingId] = useState('');

  if (attachments.length === 0) return null;

  const auth = getEnterpriseAuthSession();
  const resolvedSessionId = sessionId ?? sessionIdFromCurrentPath();
  const resolvedTenantId = tenantId ?? auth?.user.tenant_id;
  const canDownload = Boolean(resolvedSessionId && resolvedTenantId);

  const images = attachments.filter(
    (attachment): attachment is ChatAttachmentRead & { data_url: string } => (
      attachment.kind === 'image' && Boolean(attachment.data_url)
    ),
  );
  const files = attachments.filter((attachment) => !(attachment.kind === 'image' && attachment.data_url));

  async function downloadAttachment(attachment: ChatAttachmentRead) {
    if (!canDownload || !resolvedSessionId || !resolvedTenantId || downloadingId) return;
    setDownloadingId(attachment.id);
    try {
      const blob = await api.blob(
        `/api/chat/sessions/${encodeURIComponent(resolvedSessionId)}/attachments/`
          + `${encodeURIComponent(attachment.id)}?tenant_id=${encodeURIComponent(resolvedTenantId)}`,
      );
      const objectUrl = window.URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = attachment.filename || 'attachment';
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(objectUrl);
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '附件下载失败');
    } finally {
      setDownloadingId('');
    }
  }

  function fileChip(attachment: ChatAttachmentRead) {
    const isDownloading = downloadingId === attachment.id;
    const body = (
      <>
        <StaffdeckIcon name={attachment.kind === 'pdf' ? 'file' : 'folder'} size={12} />
        <span className="cv2-attach__name" data-i18n-ignore>{attachment.filename}</span>
        <span className="cv2-attach__meta" data-i18n-ignore>
          {isDownloading ? '下载中' : (attachment.error || attachmentTypeLabel(attachment))}
        </span>
      </>
    );
    if (!canDownload || attachment.error) {
      return (
        <span className="cv2-attach" key={attachment.id} title={attachment.filename}>
          {body}
        </span>
      );
    }
    return (
      <button
        type="button"
        className="cv2-attach cv2-attach--button"
        key={attachment.id}
        disabled={isDownloading}
        aria-busy={isDownloading}
        aria-label={`下载附件 ${attachment.filename}`}
        title={`${attachment.filename}（点击下载）`}
        onClick={() => void downloadAttachment(attachment)}
      >
        {body}
      </button>
    );
  }

  return (
    <>
      <div className="cv2-attachments">
        {images.length > 0 && (
          <div className="cv2-attachments__images">
            {images.map((attachment) => (
              <button
                type="button"
                key={attachment.id}
                className="cv2-attachments__image"
                title={attachment.filename}
                aria-label={`查看附件图片 ${attachment.filename}`}
                onClick={() => setPreviewImage({
                  src: attachment.data_url,
                  name: attachment.filename,
                })}
              >
                <img src={attachment.data_url} alt={attachment.filename} loading="lazy" decoding="async" />
              </button>
            ))}
          </div>
        )}
        {files.length > 0 && (
          <div className="cv2-attachments__files">
            {files.map((attachment) => fileChip(attachment))}
          </div>
        )}
      </div>

      <Dialog
        open={Boolean(previewImage)}
        onOpenChange={(open) => {
          if (!open) setPreviewImage(null);
        }}
      >
        <DialogContent
          className="max-w-[min(960px,94vw)] gap-0 rounded-[16px] bg-white p-[10px] ring-[0.5px] ring-[rgba(24,24,26,0.16)]"
          showCloseButton={false}
          aria-describedby={undefined}
          data-testid="chat-v2-attachment-preview"
        >
          <DialogTitle className="sr-only">{previewImage?.name ?? '附件图片'}</DialogTitle>
          {previewImage && (
            <>
              <img
                className="block max-h-[78vh] w-full rounded-[10px] object-contain"
                src={previewImage.src}
                alt={previewImage.name}
              />
              <div className="mt-[8px] flex items-center justify-between gap-[10px]">
                <span className="min-w-0 truncate text-[12px] text-[#4b4b50]" data-i18n-ignore>
                  {previewImage.name}
                </span>
                <DialogClose asChild>
                  <button
                    type="button"
                    className="inline-flex h-[28px] items-center rounded-[7px] border border-[#e4e7ec] bg-white px-[10px] text-[12px] text-[#505967] transition-colors hover:bg-[#f4f5f6]"
                  >
                    关闭
                  </button>
                </DialogClose>
              </div>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
