import {
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  notify,
} from '@/components/ui';
import { Copy, Globe, RefreshCw } from 'lucide-react';
import { useEffect, useState } from 'react';

import { ApiError, api } from '../api/client';
import { copyTextToClipboard } from '../lib/clipboard';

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

/** 轮询间隔：面板换 token 是一次上游往返，比这更密只会把请求叠在它上面。 */
const POLL_INTERVAL_MS = 5000;

const CAPABILITIES = ['自动签到', '自动完成旅行任务巡检'];

type Phase = 'idle' | 'starting' | 'waiting' | 'done' | 'expired' | 'error';

/**
 * 积分助手：把本人的 WorkBuddy 账号授权给平台。
 *
 * 用户登录不了 workbuddy2api-panel，所以这里只代理一件事：点「授权」→ 后端向
 * 面板申请一次性授权地址 → 用户在自己浏览器里登录同意 → 本弹窗每 5s 问一次
 * 后端 → 面板换到 token 后直接落进它自己的账号池。
 *
 * 不展示账号列表、也不保存任何记录：授权完成，账号就归面板了。
 */
export default function WorkbuddyAuthDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<Phase>('idle');
  const [auth, setAuth] = useState<StartResponse | null>(null);
  const [message, setMessage] = useState('');
  const [remaining, setRemaining] = useState(0);

  // 关闭时把状态清空，下次打开回到「未开始」，不会残留上一轮的授权地址
  useEffect(() => {
    if (open) return;
    setPhase('idle');
    setAuth(null);
    setMessage('');
    setRemaining(0);
    setAttempt(0);
  }, [open]);

  // 发起授权：点「授权 WorkBuddy 账号」或「重新获取」时触发。
  useEffect(() => {
    if (!open || phase !== 'starting') return;
    let cancelled = false;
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
  }, [open, phase, attempt]);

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
          setMessage(`授权完成${res.nickname ? `：${res.nickname}` : ''}`);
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

  const openAuthPage = () => {
    if (!auth?.url) return;
    window.open(auth.url, '_blank', 'noopener,noreferrer');
  };

  const copyUrl = async () => {
    if (!auth?.url) return;
    try {
      await copyTextToClipboard(auth.url);
      notify.success('授权链接已复制');
    } catch {
      notify.error('复制失败，请手动选中链接复制');
    }
  };

  const busy = phase === 'starting' || phase === 'waiting';
  const minutes = Math.floor(remaining / 60);
  const seconds = remaining % 60;

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && !busy) onClose();
      }}
    >
      <DialogContent
        aria-describedby="workbuddy-auth-description"
        data-i18n-ignore
        className="flex max-h-[calc(100dvh-3rem)] w-[calc(100%-2rem)] flex-col gap-0 overflow-hidden rounded-[18px] border-0 bg-[#f2f1ee] p-0 shadow-[0_28px_80px_rgba(24,31,46,0.20)] sm:max-w-[520px]"
      >
        <DialogHeader className="border-b border-[#ecebe7] bg-white px-[26px] py-[22px]">
          <div className="flex items-center gap-[12px]">
            <span className="grid size-[38px] place-items-center rounded-[12px] bg-[#18181a] text-white">
              <Globe className="size-[18px]" />
            </span>
            <div>
              <DialogTitle className="text-[16px] font-semibold text-[#18181a]">积分助手</DialogTitle>
              <DialogDescription
                id="workbuddy-auth-description"
                className="mt-[5px] text-[12px] text-[#6d6d72]"
              >
                授权一次，签到和任务巡检都由平台代跑。
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>

        <div className="min-h-0 flex-1 space-y-[16px] overflow-y-auto px-[26px] py-[22px]">
          <section className="rounded-[16px] border border-[#e4e8ef] bg-white p-[16px]">
            <h3 className="text-[13px] font-semibold text-[#18181a]">授权后自动帮你做</h3>
            <div className="mt-[10px] flex flex-col gap-[8px]">
              {CAPABILITIES.map((item, index) => (
                <div key={item} className="flex items-center gap-[10px]">
                  <span className="inline-flex size-[19px] shrink-0 items-center justify-center rounded-full bg-[#eef2ff] text-[11px] font-medium text-[#1a71ff]">
                    {index + 1}
                  </span>
                  <span className="text-[13px] text-[#252932]">{item}</span>
                </div>
              ))}
            </div>
            <p className="mt-[12px] text-[11px] leading-[17px] text-[#8a92a3]">
              仅需授权一次，无需再重复操作。授权过程使用官方接口，无安全风险。
            </p>
          </section>

          {auth?.url ? (
            <section className="rounded-[16px] border border-[#e4e8ef] bg-white p-[16px]" aria-live="polite">
              <div className="text-[12px] font-medium text-[#3d3d3f]">授权地址</div>
              <div className="mt-[6px] break-all font-mono text-[11px] leading-[1.5] text-[#6d6d72]">
                {auth.url}
              </div>
              <div className="mt-[12px] flex items-center gap-[8px]">
                <Button
                  type="button"
                  onClick={openAuthPage}
                  className="h-[32px] rounded-[10px] bg-[#18181a] px-[14px] text-[12px] text-white hover:bg-[#2c2c30]"
                >
                  打开授权页面
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => void copyUrl()}
                  className="h-[32px] rounded-[10px] border-[#e2e6ed] px-[12px] text-[12px] text-[#5e687c] hover:bg-[#f4f6f9]"
                >
                  <Copy className="size-[13px]" />
                  复制链接
                </Button>
              </div>
            </section>
          ) : null}

          <div
            className={`flex items-start gap-[8px] text-[12px] ${
              phase === 'expired' || phase === 'error' ? 'text-[#bd4141]' : 'text-[#6d6d72]'
            }`}
          >
            {busy && (
              <span
                aria-hidden
                className="mt-[4px] size-[10px] shrink-0 animate-spin rounded-full border-2 border-[#d6d1c9] border-t-[#1a71ff]"
              />
            )}
            <span>
              {message}
              {phase === 'waiting' && remaining > 0 && (
                <span className="text-[#8a92a3]">
                  （链接 {minutes}:{String(seconds).padStart(2, '0')} 后过期）
                </span>
              )}
            </span>
          </div>
        </div>

        <div className="flex items-center justify-end gap-[8px] border-t border-[#ecebe7] bg-white px-[26px] py-[16px]">
          {(phase === 'expired' || phase === 'error') && (
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                setPhase('starting');
                setAttempt((value) => value + 1);
              }}
              className="h-[32px] rounded-[10px] border-[#e2e6ed] px-[14px] text-[12px] text-[#5e687c] hover:bg-[#f4f6f9]"
            >
              <RefreshCw className="size-[13px]" />
              重新获取
            </Button>
          )}
          {phase === 'idle' || phase === 'done' ? (
            <Button
              type="button"
              onClick={phase === 'done' ? onClose : () => setPhase('starting')}
              className="h-[32px] rounded-[10px] bg-[#18181a] px-[16px] text-[12px] text-white hover:bg-[#2c2c30]"
            >
              {phase === 'done' ? '完成' : '授权 WorkBuddy 账号'}
            </Button>
          ) : (
            <Button
              type="button"
              variant="outline"
              disabled={phase === 'starting'}
              onClick={onClose}
              className="h-[32px] rounded-[10px] border-[#e2e6ed] px-[14px] text-[12px] text-[#5e687c] hover:bg-[#f4f6f9]"
            >
              取消
            </Button>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
