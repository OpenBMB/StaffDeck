import { useEffect, useState } from 'react';

import { ApiError, api } from '../api/client';
import type { EnterpriseAuthUser } from '../auth';
import { notify } from '@/components/ui/app-toast';
import { Button } from '@/components/ui/button';

/** 与后端 app/api/workbuddy.py 的响应模型一一对应。 */
interface StartResponse {
  state: string;
  url: string;
  realm: string;
  expires_in: number;
}

interface PollResponse {
  done: boolean;
  message: string;
  uid: string;
  nickname: string;
}

type Props = {
  currentUser: EnterpriseAuthUser | null;
};

/** 轮询间隔：面板换 token 是一次上游往返，比这更密只会把请求叠在它上面。 */
const POLL_INTERVAL_MS = 5000;

/**
 * WorkBuddy 账号授权页。
 *
 * 用户登录不了 workbuddy2api-panel，所以这里只代理一件事：
 * 点「添加账号」→ 后端向面板申请一次性授权地址 → 用户在自己浏览器里登录同意 →
 * 本页每 5s 问一次后端 → 面板换到 token 后直接落进它自己的账号池。
 *
 * 本页不展示账号列表也不保存任何记录：授权完成，账号就归面板了。
 */
export default function WorkbuddyPage({ currentUser }: Props) {
  const [addOpen, setAddOpen] = useState(false);

  return (
    <div className="mx-auto w-full max-w-[1040px] px-[32px] py-[28px]">
      <header className="mb-[24px]">
        <h1 className="text-[26px] font-semibold tracking-tight text-[#1a1a1a]">WorkBuddy 账号</h1>
        <p className="mt-[6px] text-[14px] text-[#6b6b6f]">
          在这里把 WorkBuddy 账号授权给平台，授权由你本人在浏览器里完成，平台不会接触你的密码。
          {currentUser && (
            <span className="text-[#8a8a8f]">
              （当前登录：{currentUser.display_name || currentUser.username}）
            </span>
          )}
        </p>
      </header>

      <section className="rounded-[20px] border border-[#e8e6e1] bg-white p-[24px] shadow-[0_1px_2px_rgba(26,26,26,0.04)]">
        <div className="flex items-start justify-between gap-[16px]">
          <div>
            <h2 className="text-[16px] font-medium text-[#1a1a1a]">授权账号</h2>
            <p className="mt-[4px] text-[13px] leading-[1.6] text-[#6b6b6f]">
              授权完成后账号会直接进入平台的 WorkBuddy 账号池，无需在这里再做别的操作。
            </p>
          </div>
          <Button onClick={() => setAddOpen(true)} className="shrink-0">
            添加账号
          </Button>
        </div>

        <div className="mt-[20px] grid gap-[10px] sm:grid-cols-3">
          {[
            ['1. 发起', '点「添加账号」，平台向 WorkBuddy 申请一个一次性授权地址'],
            ['2. 你本人授权', '在打开的页面里登录并同意，平台拿不到你的密码'],
            ['3. 自动完成', '本页每 5 秒确认一次，成功后账号就进入账号池'],
          ].map(([title, desc]) => (
            <div
              key={title}
              className="rounded-[12px] border border-[#eeece7] bg-[#fcfcfb] px-[14px] py-[12px]"
            >
              <div className="text-[13px] font-medium text-[#1a1a1a]">{title}</div>
              <div className="mt-[4px] text-[12px] leading-[1.5] text-[#6b6b6f]">{desc}</div>
            </div>
          ))}
        </div>
      </section>

      <AddAccountDialog open={addOpen} onClose={() => setAddOpen(false)} />
    </div>
  );
}

type DialogPhase = 'starting' | 'waiting' | 'done' | 'expired' | 'error';

/**
 * 添加账号弹窗：发起授权 + 每 5s 轮询 + 打开授权页。
 *
 * 为什么不在 start 之后自动 window.open：start 是异步的，浏览器会把「非用户手势
 * 触发的弹窗」拦掉，用户只会看到什么都没发生。所以授权页统一由弹窗里的按钮打开，
 * 同时把原始地址摆在明面上（复制/手动打开），弹窗被拦也有退路。
 */
function AddAccountDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<DialogPhase>('starting');
  const [auth, setAuth] = useState<StartResponse | null>(null);
  const [message, setMessage] = useState('');
  const [remaining, setRemaining] = useState(0);

  // 发起授权：open 或「重新获取」都会重跑一次。
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setPhase('starting');
    setAuth(null);
    setMessage('正在向 WorkBuddy 申请授权地址…');

    void (async () => {
      try {
        const res = await api.post<StartResponse>('/api/enterprise/workbuddy/oauth/start', {});
        if (cancelled) return;
        setAuth(res);
        setPhase('waiting');
        setMessage('等待你在浏览器里完成授权…');
        setRemaining(res.expires_in || 0);
      } catch (error) {
        if (cancelled) return;
        setPhase('error');
        setMessage(error instanceof Error ? error.message : '发起授权失败');
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [open, attempt]);

  // 有效期倒计时：面板侧 state 的 TTL 是 15 分钟，过期后只能重来，
  // 提前把剩余时间摆出来，避免用户对着「等待中」干等。
  useEffect(() => {
    if (phase !== 'waiting') return;
    const timer = window.setInterval(() => {
      setRemaining((value) => (value > 0 ? value - 1 : 0));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [phase]);

  // 轮询：inFlight 防叠请求，settled 保证成功后只收尾一次（5s 定时器不等 async）。
  useEffect(() => {
    if (!open || phase !== 'waiting' || !auth) return;
    let inFlight = false;
    let settled = false;

    const tick = async () => {
      if (inFlight || settled) return;
      inFlight = true;
      try {
        const res = await api.get<PollResponse>(
          `/api/enterprise/workbuddy/oauth/poll?state=${encodeURIComponent(auth.state)}`,
        );
        if (settled) return;
        if (res.done) {
          settled = true;
          setPhase('done');
          setMessage(`授权完成${res.nickname ? `：${res.nickname}` : ''}，账号已进入平台的账号池。`);
          notify.success('WorkBuddy 账号授权成功');
          return;
        }
        // "processing" = 面板正在向上游换 token，别写成「等待授权」让用户以为没动静
        setMessage(res.message === 'processing' ? '正在确认授权结果…' : '等待你在浏览器里完成授权…');
      } catch (error) {
        if (settled) return;
        if (error instanceof ApiError && error.status === 404) {
          settled = true;
          setPhase('expired');
          setMessage('授权链接已过期，请重新获取。');
          return;
        }
        // 网络抖动 / 面板 5xx 不打断流程：下一个 5s 自然重试
      } finally {
        inFlight = false;
      }
    };

    void tick();
    const timer = window.setInterval(() => void tick(), POLL_INTERVAL_MS);
    return () => {
      settled = true;
      window.clearInterval(timer);
    };
  }, [open, phase, auth]);

  // 关闭时清掉上一轮的状态，下次打开从「发起」开始
  useEffect(() => {
    if (open) return;
    setPhase('starting');
    setAuth(null);
    setMessage('');
    setRemaining(0);
  }, [open]);

  if (!open) return null;

  const openAuthPage = () => {
    if (!auth?.url) return;
    window.open(auth.url, '_blank', 'noopener,noreferrer');
  };

  const copyUrl = async () => {
    if (!auth?.url) return;
    try {
      await navigator.clipboard.writeText(auth.url);
      notify.success('授权链接已复制');
    } catch {
      notify.error('复制失败，请手动选中链接复制');
    }
  };

  const minutes = Math.floor(remaining / 60);
  const seconds = remaining % 60;

  const busy = phase === 'starting' || phase === 'waiting';

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-[24px]">
      <div className="w-full max-w-[520px] rounded-[20px] bg-white p-[28px] shadow-xl">
        <h3 className="text-[17px] font-semibold text-[#1a1a1a]">添加 WorkBuddy 账号</h3>
        <p className="mt-[6px] text-[13px] text-[#6b6b6f]">
          授权会在浏览器里完成，平台不会接触你的密码。请使用你要授权的那个账号登录。
        </p>

        <div className="mt-[18px] flex flex-col gap-[12px]">
          {auth?.url ? (
            <div className="rounded-[12px] border border-[#eeece7] bg-[#fcfcfb] px-[14px] py-[12px]">
              <div className="text-[12px] font-medium text-[#3d3d3f]">授权地址</div>
              <div className="mt-[6px] break-all font-mono text-[12px] leading-[1.5] text-[#4a4a4d]">
                {auth.url}
              </div>
              <div className="mt-[10px] flex items-center gap-[8px]">
                <Button onClick={openAuthPage} className="h-[32px] px-[14px] text-[13px]">
                  打开授权页面
                </Button>
                <button
                  type="button"
                  onClick={() => void copyUrl()}
                  className="text-[12px] text-[#1a71ff] hover:text-[#0f5ed7]"
                >
                  复制链接
                </button>
              </div>
            </div>
          ) : (
            <div className="rounded-[12px] border border-dashed border-[#e0ded9] px-[14px] py-[18px] text-center text-[13px] text-[#8a8a8f]">
              {phase === 'starting' ? '正在申请授权地址…' : '暂无可用授权地址'}
            </div>
          )}

          <div
            className={`flex items-start gap-[8px] text-[13px] ${
              phase === 'expired' || phase === 'error' ? 'text-[#b4483c]' : 'text-[#6b6b6f]'
            }`}
          >
            {busy && (
              <span
                aria-hidden
                className="mt-[5px] size-[10px] shrink-0 animate-spin rounded-full border-2 border-[#d6d1c9] border-t-[#1a71ff]"
              />
            )}
            <span>
              {message}
              {phase === 'waiting' && remaining > 0 && (
                <span className="text-[#8a8a8f]">
                  （链接 {minutes}:{String(seconds).padStart(2, '0')} 后过期）
                </span>
              )}
            </span>
          </div>
        </div>

        <div className="mt-[22px] flex items-center justify-end gap-[8px]">
          {(phase === 'expired' || phase === 'error') && (
            <Button
              variant="outline"
              onClick={() => setAttempt((value) => value + 1)}
              className="h-[32px] px-[14px] text-[13px]"
            >
              重新获取
            </Button>
          )}
          <Button variant="outline" onClick={onClose} className="h-[32px] px-[14px] text-[13px]">
            {phase === 'done' ? '完成' : '取消'}
          </Button>
        </div>
      </div>
    </div>
  );
}
