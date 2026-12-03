import { useEffect, useRef, useState, type ReactNode } from 'react';

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui';
import { Button as UIButton } from '@/components/ui/button';
import { notify } from '@/components/ui/app-toast';
import { cn } from '@/lib/utils';
import { Bell, Globe, KeyRound, Puzzle } from 'lucide-react';
import { useNavigate } from 'react-router-dom';

import { EnterpriseRoute } from '../enums/routes';

import IconChevronDown from '../assets/icons/chevron-down.svg?react';
import IconEdit from '../assets/icons/edit.svg?react';
import IconLogout from '../assets/icons/logout.svg?react';
import { api } from '../api/client';
import {
  getEnterpriseAuthSession,
  mergeEnterpriseAuthSessionUser,
  setEnterpriseAuthSession,
  type EnterpriseAuthUser,
} from '../auth';
import { fetchUnreadNotificationCount } from '../lib/unreadNotifications';
import LanguageSwitcher from './LanguageSwitcher';
import AccountApiKeyDialog from './AccountApiKeyDialog';
import WorkbuddyAuthDialog from './WorkbuddyAuthDialog';
import EditDepartmentDialog from './EditDepartmentDialog';
import UserNotificationsDialog, { NOTIFICATIONS_CHANGED_EVENT } from './UserNotificationsDialog';

/** 只允许 http/https/data:image/blob 协议的图片地址,其余一律视为无效。 */
function safeImageUrl(value: string): string {
  const text = value.trim();
  if (!text) return '';
  try {
    const parsed = new URL(text, window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return parsed.href;
    if (parsed.protocol === 'blob:') return parsed.href;
    if (parsed.protocol === 'data:' && /^data:image\//i.test(text)) return text;
  } catch {
    // 非法 URL 视为无效
  }
  return '';
}

export type AppHeaderProps = {
  /**
   * Page-specific content rendered on the left side of the header. When
   * provided it takes precedence over the `title` / `description` fields.
   */
  left?: ReactNode;
  /** Convenience field for the left slot's title line. Ignored when `left` is set. */
  title?: ReactNode;
  /** Convenience field for the left slot's description line. Ignored when `left` is set. */
  description?: ReactNode;
  /**
   * Custom content for the right side of the header. When provided it fully
   * replaces the default user avatar / logout dropdown (used e.g. on the
   * signed-out login page which shows a theme toggle + login button instead).
   */
  right?: ReactNode;
  /** Called when the logout menu item is clicked. */
  onLogout?: () => void;
  /** Current user's display name, used for the avatar initial. */
  userName?: string;
  className?: string;
};

/**
 * Global page header. The right side shows a user avatar button whose dropdown
 * holds the logout action; the left side is provided per-page via the `left`
 * slot, or via the `title` / `description` convenience fields. When `left` is
 * passed it is rendered as-is and the convenience fields are ignored.
 * Pass `right` to override the default avatar with page-specific actions.
 */
export default function AppHeader({
  left,
  title,
  description,
  right,
  onLogout,
  userName,
  className,
}: AppHeaderProps) {
  const [user, setUser] = useState(() => getEnterpriseAuthSession()?.user);
  const [uploadPreviewUrl, setUploadPreviewUrl] = useState('');
  const uploadPreviewUrlRef = useRef('');
  const [avatarBlobUrl, setAvatarBlobUrl] = useState('');
  const avatarBlobUrlRef = useRef('');
  const [avatarSaving, setAvatarSaving] = useState(false);
  const [apiKeyOpen, setApiKeyOpen] = useState(false);
  const [workbuddyOpen, setWorkbuddyOpen] = useState(false);
  const [changePasswordOpen, setChangePasswordOpen] = useState(false);
  const [editDepartmentOpen, setEditDepartmentOpen] = useState(false);
  const [notificationsOpen, setNotificationsOpen] = useState(false);
  const [unreadNotificationCount, setUnreadNotificationCount] = useState(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const navigate = useNavigate();

  const displayName = user?.display_name || user?.username || '';
  const initial = (displayName || userName || '').trim()?.[0]?.toUpperCase();
  const isAdmin = user?.role === 'admin';
  // avatar_url 是资源指针(非图片地址):渲染只用预览/已拉取的 blob URL
  const avatarUrl = uploadPreviewUrl || avatarBlobUrl;
  // 仅放行 http/https/data:image/blob 协议,阻止 javascript: 等可执行协议注入
  const safeAvatarUrl = safeImageUrl(avatarUrl);

  // blob URL 由 ref 跟踪:替换/清除/组件卸载时都能 revoke 到最新值,不受闭包快照影响
  function replaceTrackedUrl(ref: { current: string }, set: (v: string) => void, next: string) {
    const prev = ref.current;
    if (prev && prev !== next) URL.revokeObjectURL(prev);
    ref.current = next;
    set(next);
  }

  function replaceUploadPreview(next: string) {
    replaceTrackedUrl(uploadPreviewUrlRef, setUploadPreviewUrl, next);
  }

  function replaceAvatarBlob(next: string) {
    replaceTrackedUrl(avatarBlobUrlRef, setAvatarBlobUrl, next);
  }

  function clearUploadPreview() {
    replaceUploadPreview('');
    if (fileInputRef.current) fileInputRef.current.value = '';
  }

  // 头像二进制不随 login/me 内联:凭指针用认证请求拉字节,转 blob URL 渲染
  async function loadAvatar() {
    const session = getEnterpriseAuthSession();
    if (!session?.token || !session.user?.avatar_url) {
      replaceAvatarBlob('');
      return;
    }
    try {
      const apiBase = import.meta.env.VITE_API_BASE_URL || '';
      const response = await fetch(`${apiBase}/api/auth/me/avatar`, {
        headers: { Authorization: `Bearer ${session.token}` },
      });
      if (!response.ok) {
        replaceAvatarBlob('');
        return;
      }
      const blob = await response.blob();
      replaceAvatarBlob(URL.createObjectURL(blob));
    } catch {
      // 头像加载失败不阻断,回退为首字母
    }
  }

  const avatarPointer = user?.avatar_url || '';
  const userId = user?.id || '';

  useEffect(() => {
    let cancelled = false;
    // force=true：轮询/聚焦是「可能过期了」的重新确认；而同一批次里多个
    // AppHeader 实例的首挂载会共享一次真实请求（见 unreadNotifications）。
    const loadUnread = (force = false) => {
      if (!getEnterpriseAuthSession()?.token) {
        setUnreadNotificationCount(0);
        return;
      }
      fetchUnreadNotificationCount({ force })
        .then((count) => {
          if (!cancelled) setUnreadNotificationCount(count);
        })
        .catch(() => {
          if (!cancelled) setUnreadNotificationCount(0);
        });
    };
    // 首挂载不强制：DistillPage 与路由页两份 header 会同时挂载，强制会让
    // TTL 失效、退回到各发一个请求。标记已读后的刷新走事件，那里才需要真实
    // 的新值。
    loadUnread();
    const timer = window.setInterval(() => loadUnread(true), 300_000);
    const onChange = () => loadUnread(true);
    window.addEventListener(NOTIFICATIONS_CHANGED_EVENT, onChange);
    window.addEventListener('focus', onChange);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.removeEventListener(NOTIFICATIONS_CHANGED_EVENT, onChange);
      window.removeEventListener('focus', onChange);
    };
  }, [userId]);

  useEffect(() => {
    void loadAvatar();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [avatarPointer, userId]);

  useEffect(
    () => () => {
      if (uploadPreviewUrlRef.current) URL.revokeObjectURL(uploadPreviewUrlRef.current);
      if (avatarBlobUrlRef.current) URL.revokeObjectURL(avatarBlobUrlRef.current);
    },
    [],
  );

  async function refreshSessionUser() {
    const session = getEnterpriseAuthSession();
    if (!session?.token) return;
    try {
      const fresh = await api.get<EnterpriseAuthUser>('/api/auth/me');
      setEnterpriseAuthSession(mergeEnterpriseAuthSessionUser(session, fresh));
      setUser(fresh);
    } catch {
      // 头像操作已成功时会话刷新失败不阻断,下次登录/刷新自然同步
    }
  }

  // 选图即传:本地预览乐观渲染,成功后刷新会话;失败回滚并提示
  async function pickAvatar(file: File | null) {
    if (!file || avatarSaving) return;
    clearUploadPreview();
    const objectUrl = URL.createObjectURL(file);
    replaceUploadPreview(objectUrl);
    setAvatarSaving(true);
    try {
      const session = getEnterpriseAuthSession();
      const form = new FormData();
      form.append('file', file);
      const apiBase = import.meta.env.VITE_API_BASE_URL || '';
      const response = await fetch(`${apiBase}/api/auth/me/avatar`, {
        method: 'PUT',
        headers: session?.token ? { Authorization: `Bearer ${session.token}` } : {},
        body: form,
      });
      if (!response.ok) throw new Error('上传头像失败');
      notify.success('头像已更新');
      await refreshSessionUser();
      // 覆盖上传时指针字符串不变,effect 不会重触发,显式重拉头像字节
      await loadAvatar();
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '上传头像失败');
    } finally {
      setAvatarSaving(false);
      clearUploadPreview();
    }
  }

  async function removeAvatar() {
    if (avatarSaving) return;
    setAvatarSaving(true);
    try {
      await api.delete('/api/auth/me/avatar');
      notify.success('头像已移除');
      await refreshSessionUser();
      await loadAvatar();
    } catch (error) {
      notify.error(error instanceof Error ? error.message : '移除头像失败');
    } finally {
      setAvatarSaving(false);
    }
  }

  const leftContent = left ?? (
    (title !== undefined || description !== undefined) ? (
      <div className="flex min-h-[40px] flex-col justify-center gap-[4px]">
        {title !== undefined && (
          <p className="text-[16px] font-medium leading-[normal] text-[#3d3d3f]">{title}</p>
        )}
        {description !== undefined && (
          <p className="text-[14px] leading-[normal] text-[#6d6d72]">{description}</p>
        )}
      </div>
    ) : null
  );

  return (
    <header className={cn('flex w-full items-start gap-[16px]', className)}>
      <div className="min-w-0 flex-1">{leftContent}</div>
      <div className="flex h-[32px] shrink-0 items-center gap-[8px]">
        <LanguageSwitcher />
        {right !== undefined ? right : (
          <DropdownMenu>
            <DropdownMenuTrigger
              aria-label="账户菜单"
              className="flex h-[32px] shrink-0 items-center gap-[8px] rounded-[10px] pl-[4px] pr-[8px] outline-none"
            >
              <span className="relative grid size-[32px] shrink-0 place-items-center overflow-visible rounded-full bg-[#eef1fb] text-[14px] font-medium leading-none text-[#7e96dc]">
                <span className="grid size-full place-items-center overflow-hidden rounded-full">
                  {safeAvatarUrl ? (
                    <img src={safeAvatarUrl} alt="" className="size-full object-cover" />
                  ) : (
                    (initial ?? '--')
                  )}
                </span>
                {unreadNotificationCount > 0 && (
                  <span
                    aria-label="有未读消息"
                    className="absolute right-0 top-0 size-[8px] rounded-full bg-[#f5483b] ring-[1.5px] ring-white"
                  />
                )}
              </span>
              <IconChevronDown className="size-[14px] shrink-0 text-[#6d6d72]" />
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="end"
              className="w-fit min-w-0 rounded-[14px] border-0 bg-white p-[6px] shadow-[0px_16px_15px_rgba(0,0,0,0.1)] ring-0 [--accent:#f2f1ee] [--accent-foreground:#18181A]"
            >
              {user && (
                <>
                  <div className="flex max-w-[240px] flex-col gap-[10px] px-[12px] pt-[8px] pb-[12px]">
                    <div className="flex items-center gap-[10px]">
                      <div className="relative shrink-0">
                        <button
                          type="button"
                          title="更换头像"
                          aria-label="更换头像"
                          onClick={() => {
                            // 打开文件对话框前清空 input,确保重复选择同一文件也能触发 onChange
                            if (fileInputRef.current) fileInputRef.current.value = '';
                            fileInputRef.current?.click();
                          }}
                          className={cn(
                            'block size-[40px] overflow-hidden rounded-full transition-opacity',
                            avatarSaving && 'pointer-events-none opacity-60',
                          )}
                        >
                          {safeAvatarUrl ? (
                            <img
                              src={safeAvatarUrl}
                              alt=""
                              className="size-full object-cover"
                            />
                          ) : (
                            <span className="grid size-full place-items-center bg-[#eef1fb] text-[16px] font-medium leading-none text-[#7e96dc]">
                              {initial ?? '--'}
                            </span>
                          )}
                        </button>
                        {avatarSaving && (
                          <span className="pointer-events-none absolute inset-0 grid place-items-center">
                            <span className="size-[18px] animate-spin rounded-full border-2 border-white/40 border-t-white" />
                          </span>
                        )}
                        {!avatarSaving && (
                          <span className="pointer-events-none absolute -bottom-[2px] -right-[2px] grid size-[16px] place-items-center rounded-full bg-[#18181a] text-white">
                            <IconEdit className="size-[9px]" />
                          </span>
                        )}
                      </div>
                      <div className="flex min-w-0 flex-col gap-[2px]">
                        <span className="truncate text-[14px] font-medium text-[#18181a]">
                          {displayName}
                        </span>
                        {user.username && user.username !== displayName && (
                          <span className="truncate text-[12px] text-[#6d6d72]">
                            @{user.username}
                          </span>
                        )}
                        <span className="mt-[2px] flex min-w-0 items-center gap-[4px]">
                          <span className="shrink-0 text-[12px] text-[#6d6d72]">部门</span>
                          <span className="truncate text-[12px] text-[#3d3d3f]">
                            {user?.department || '未设置'}
                          </span>
                          <button
                            type="button"
                            title="修改部门名"
                            aria-label="修改部门名"
                            onClick={() => setEditDepartmentOpen(true)}
                            className="inline-grid size-[16px] shrink-0 place-items-center text-[#a0a8bd] transition-colors hover:text-[#18181a]"
                          >
                            <IconEdit className="size-[11px]" />
                          </button>
                        </span>
                      </div>
                    </div>
                    <div className="flex items-center justify-between gap-[12px]">
                      <div className="flex items-center gap-[10px]">
                        <span
                          className={cn(
                            'inline-flex items-center rounded-full px-[12px] py-[4px] text-[10px] leading-none whitespace-nowrap',
                            isAdmin
                              ? 'bg-[#e8f0ff] text-[#1a71ff]'
                              : 'bg-[#f2f1ee] text-[#6d6d72]',
                          )}
                        >
                          {isAdmin ? '管理员' : '成员'}
                        </span>
                        {user.avatar_url && (
                          <button
                            type="button"
                            onClick={() => void removeAvatar()}
                            disabled={avatarSaving}
                            className="text-[11px] text-[#a0a8bd] transition-colors hover:text-[#d20b0b] disabled:opacity-50"
                          >
                            移除头像
                          </button>
                        )}
                      </div>
                      {isAdmin && (
                        <span className="max-w-[150px] truncate text-[11px] text-[#a0a8bd]">
                          {user.tenant_id}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="mx-[6px] mb-[6px] h-px bg-[#ecebe7]" />
                </>
              )}
              {user && (
                <DropdownMenuItem
                  onSelect={() => setNotificationsOpen(true)}
                  className="h-[36px] cursor-pointer gap-2 rounded-[10px] px-[12px] text-[14px] text-[#3d3d3f]"
                >
                  <span className="relative inline-flex size-[16px] shrink-0 items-center justify-center">
                    <Bell className="size-[16px]" />
                    {unreadNotificationCount > 0 && (
                      <span
                        aria-label="有未读消息"
                        className="absolute -right-[2px] -top-[2px] size-[7px] rounded-full bg-[#f5483b] ring-[1.5px] ring-white"
                      />
                    )}
                  </span>
                  我的消息
                  {unreadNotificationCount > 0 && (
                    <span className="ml-auto rounded-full bg-[#f5483b] px-[6px] py-[1px] text-[10px] leading-[14px] text-white">
                      {unreadNotificationCount > 99 ? '99+' : unreadNotificationCount}
                    </span>
                  )}
                </DropdownMenuItem>
              )}
              {user && (
                <DropdownMenuItem
                  onSelect={() => setApiKeyOpen(true)}
                  className="h-[36px] cursor-pointer gap-2 rounded-[10px] px-[12px] text-[14px] text-[#3d3d3f]"
                >
                  <KeyRound className="size-[16px]" />
                  API 全量密钥
                </DropdownMenuItem>
              )}
              {user && (
                <DropdownMenuItem
                  onSelect={() => navigate(EnterpriseRoute.BrowserExtension)}
                  className="h-[36px] cursor-pointer gap-2 rounded-[10px] px-[12px] text-[14px] text-[#3d3d3f]"
                >
                  <Puzzle className="size-[16px]" />
                  浏览器插件
                </DropdownMenuItem>
              )}
              {user && (
                <DropdownMenuItem
                  onSelect={() => setWorkbuddyOpen(true)}
                  className="h-[36px] cursor-pointer gap-2 rounded-[10px] px-[12px] text-[14px] text-[#3d3d3f]"
                >
                  <Globe className="size-[16px]" />
                  积分助手
                </DropdownMenuItem>
              )}
              <DropdownMenuItem
                onSelect={() => onLogout?.()}
                className="h-[36px] cursor-pointer gap-2 rounded-[10px] px-[12px] text-[14px] text-[#3d3d3f]"
              >
                <IconLogout className="size-[16px]" />
                退出登录
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      {/* 文件 input 常驻在 header 根部(不在下拉菜单内),菜单关闭也不会被卸载;
          选图即传:本地预览乐观渲染,上传成功刷新会话,失败回滚 */}
      <input
        ref={fileInputRef}
        type="file"
        accept="image/*"
        className="hidden"
        onChange={(event) => pickAvatar(event.target.files?.[0] || null)}
      />
      <AccountApiKeyDialog
        account={user ?? null}
        open={apiKeyOpen}
        onClose={() => setApiKeyOpen(false)}
      />
      <WorkbuddyAuthDialog open={workbuddyOpen} onClose={() => setWorkbuddyOpen(false)} />
      <EditDepartmentDialog
        open={editDepartmentOpen}
        currentDepartment={user?.department || ''}
        onClose={() => setEditDepartmentOpen(false)}
        onSaved={() => void refreshSessionUser()}
      />
      <UserNotificationsDialog
        open={notificationsOpen}
        onClose={() => setNotificationsOpen(false)}
      />
    </header>
  );
}
