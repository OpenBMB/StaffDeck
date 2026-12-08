import { useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import { Link2Off, LoaderCircle } from 'lucide-react';

import { api } from '@/api/client';
import { setEnterpriseAuthOverride, type EnterpriseAuthSession } from '@/auth';
import BrandLogo from '@/components/BrandLogo';
import EmployeeAvatar from '@/components/EmployeeAvatar';
import LanguageSwitcher from '@/components/LanguageSwitcher';
import StaffdeckIcon from '@/components/StaffdeckIcon';
import { formatClientMonthDayTime } from '@/lib/timezone';

import './chat/v2/chatV2.css';

import ChatDialogs from './chat/components/ChatDialogs';
import ChatV2ConnectionBanner from './chat/v2/ChatV2ConnectionBanner';
import ChatV2ErrorBoundary from './chat/v2/ChatV2ErrorBoundary';
import { useChatSession } from './chat/useChatSession';
import ComposerDock from './chat/v2/shell/ComposerDock';
import ChatV2MessageList from './chat/v2/messages/ChatV2MessageList';
import './shareChatV2.css';

const VISITOR_KEY_PREFIX = 'ultrarag_share_visitor:';

type SharePublicInfo = {
  token: string;
  agent_id: string;
  agent_name: string;
  agent_description?: string | null;
  model_label: string;
  expires_at?: string | null;
};

type VisitorSessionRead = {
  access_token: string;
  visitor_key: string;
  agent_id: string;
  model_config_id: string;
  expires_at?: string | null;
  user: {
    id: string;
    tenant_id: string;
    username: string;
    display_name?: string | null;
    role: string;
  };
};

function readVisitorKey(token: string): string {
  try {
    return window.localStorage.getItem(`${VISITOR_KEY_PREFIX}${token}`) || '';
  } catch {
    return '';
  }
}

function writeVisitorKey(token: string, visitorKey: string): void {
  try {
    window.localStorage.setItem(`${VISITOR_KEY_PREFIX}${token}`, visitorKey);
  } catch {
    // 存储不可用（隐私模式等）：退化为每次打开都是新访客，不影响对话本身
  }
}

/**
 * 数字员工分享页 —— 免登录。
 *
 * 访客身份只写进内存（`setEnterpriseAuthOverride`），不落 localStorage：
 * 否则会把同一个浏览器里已有的站内登录态冲掉。
 * 浏览器标识 `visitor_key` 存 localStorage，同一个浏览器重复打开会接续上下文。
 *
 * 视觉：独立 v2 表面，只保留品牌 / 当前员工 / 会话 / 输入区，不套站内侧栏与
 * 右栏。数据和交互仍完全复用 `useChatSession({ anonymous: true, shareMode: true })`。
 */
export default function ShareChatPage() {
  const { token = '' } = useParams<{ token: string }>();
  const [share, setShare] = useState<SharePublicInfo | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!token) {
      setError('分享链接无效');
      return;
    }
    let cancelled = false;
    setError('');
    setShare(null);
    setEnterpriseAuthOverride(null);

    void (async () => {
      try {
        const info = await api.get<SharePublicInfo>(
          `/api/public/agent-shares/${encodeURIComponent(token)}`,
        );
        const opened = await api.post<VisitorSessionRead>(
          `/api/public/agent-shares/${encodeURIComponent(token)}/session`,
          { visitor_key: readVisitorKey(token) || undefined },
        );
        if (cancelled) return;
        writeVisitorKey(token, opened.visitor_key);
        const session: EnterpriseAuthSession = {
          token: opened.access_token,
          user: {
            id: opened.user.id,
            tenant_id: opened.user.tenant_id,
            username: opened.user.username,
            display_name: opened.user.display_name || undefined,
            role: 'member',
          },
        };
        setEnterpriseAuthOverride(session);
        setShare(info);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : '分享链接打开失败');
      }
    })();

    return () => {
      cancelled = true;
      setEnterpriseAuthOverride(null);
    };
  }, [token]);

  if (error) {
    return (
      <ShareFallbackState>
        <span className="share-v2__state-icon">
          <Link2Off className="size-[20px]" />
        </span>
        <strong className="share-v2__state-title">分享链接不可用</strong>
        <p className="share-v2__state-text">{error}</p>
        <p className="share-v2__state-note">请联系发送链接的同事重新生成</p>
        <button
          type="button"
          className="share-v2__state-action"
          onClick={() => window.location.reload()}
        >
          重新加载
        </button>
      </ShareFallbackState>
    );
  }

  if (!share) {
    return (
      <ShareFallbackState>
        <span className="share-v2__state-icon is-loading">
          <LoaderCircle className="size-[20px] animate-spin" />
        </span>
        <p className="share-v2__state-text">正在进入对话…</p>
      </ShareFallbackState>
    );
  }

  return (
    <ChatV2ErrorBoundary mode="share">
      <ShareChatSurface key={token} share={share} />
    </ChatV2ErrorBoundary>
  );
}

function ShareChatSurface({ share }: { share: SharePublicInfo }) {
  const chat = useChatSession({ anonymous: true, shareMode: true });
  const agent = chat.displayedAgent;
  const expiry = share.expires_at
    ? `分享链接将于 ${formatExpiry(share.expires_at)} 失效`
    : '长期有效';

  return (
    <div className="chat-v2 share-v2">
      <header className="share-v2__head">
        <BrandLogo markSize={20} className="share-v2__logo" />
        <span className="share-v2__divider" aria-hidden="true" />
        <div className="share-v2__agent">
          {agent ? (
            <EmployeeAvatar
              agent={agent}
              size={30}
              radius={15}
            />
          ) : (
            <span className="share-v2__avatar-empty" aria-hidden="true">
              <StaffdeckIcon name="robot" size={15} />
            </span>
          )}
          <div className="share-v2__agent-meta">
            <strong className="share-v2__agent-name">{share.agent_name}</strong>
            <span className="share-v2__agent-sub">{expiry}</span>
          </div>
        </div>
        <LanguageSwitcher className="share-v2__lang" />
        <span className="share-v2__badge">{/* i18n source: 免登录体验 */}免登录体验</span>
      </header>

      <main className="share-v2__main">
        <ChatV2ConnectionBanner />
        <ChatV2MessageList chat={chat} />
        <ComposerDock chat={chat} hideModelSelector hideScheduledTask />
      </main>

      {/* 引用详情、模型配置等既有弹窗；分享页只读不会触发重命名/删除。 */}
      <ChatDialogs chat={chat} />
    </div>
  );
}

function ShareFallbackState({ children }: { children: React.ReactNode }) {
  return (
    <div className="chat-v2 share-v2">
      <header className="share-v2__head">
        <BrandLogo markSize={20} className="share-v2__logo" />
        <span className="share-v2__divider" aria-hidden="true" />
        <strong className="share-v2__agent-name">分享对话</strong>
      </header>
      <div className="share-v2__fallback">
        <div className="share-v2__state">{children}</div>
      </div>
    </div>
  );
}

function formatExpiry(value: string): string {
  // 后端 expires_at 是 naive UTC，直接用 new Date 会按本地时间解析（东八区早 8 小时）
  return formatClientMonthDayTime(value, value);
}