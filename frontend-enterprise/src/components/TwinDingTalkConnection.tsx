import { Link2, LoaderCircle, Sparkles } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';

import { api, ApiError } from '@/api/client';
import { Button } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { TwinFeishuStatus } from './TwinFeishuConnection';

type AuthorizationState = 'idle' | 'starting' | 'pending' | 'processing' | 'connected' | 'expired' | 'failed';

export type TwinDingTalkStatus = TwinFeishuStatus & {
  verification_url?: string | null;
  authorization_id?: string | null;
  authorization_state?: AuthorizationState;
  authorization_expires_at?: number | null;
};

const API_PATH = '/api/enterprise/agents/personal-twin/dingtalk';

function authorizationInProgress(state?: AuthorizationState): boolean {
  return state === 'starting' || state === 'pending' || state === 'processing';
}

export function dingTalkAuthorizationUrl(value: unknown): string {
  if (typeof value !== 'string') return '';
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && !url.port && !url.username && !url.password
        && (url.hostname === 'dingtalk.com' || url.hostname.endsWith('.dingtalk.com'))) {
      return value;
    }
  } catch {
    // Invalid or absent provider URL.
  }
  return '';
}

export function dingTalkDocumentAuthorization(error: unknown): string {
  if (!(error instanceof ApiError) || error.code !== 'DINGTALK_DOCUMENT_AUTH_REQUIRED') return '';
  try {
    return dingTalkAuthorizationUrl(JSON.parse(error.body)?.detail?.verification_url);
  } catch {
    return '';
  }
}

export default function TwinDingTalkConnection({
  tenantId, agentId, status, onStatus, disabled, onAutoLearn, reading, documentAuthorization,
}: {
  tenantId: string;
  agentId?: string;
  status: TwinDingTalkStatus | null;
  onStatus: (status: TwinDingTalkStatus) => void;
  disabled: boolean;
  onAutoLearn: () => void;
  reading: boolean;
  documentAuthorization: string;
}) {
  const { t } = useI18n();
  const [action, setAction] = useState<'connect' | 'confirm' | null>(null);
  const [error, setError] = useState('');
  const [checkedManually, setCheckedManually] = useState(false);
  const [retry, setRetry] = useState(0);
  const [clock, setClock] = useState(Date.now);
  const learn = useRef(onAutoLearn);
  const waiting = useRef<string | null>(null);
  const pollRequest = useRef<AbortController | null>(null);
  const actionRequest = useRef<AbortController | null>(null);
  const tenant = 'tenant_id=' + encodeURIComponent(tenantId);
  const params = agentId ? tenant + '&agent_id=' + encodeURIComponent(agentId) : tenant;
  const state = status?.authorization_state;
  const verifying = authorizationInProgress(state);
  const verificationUrl = dingTalkAuthorizationUrl(status?.verification_url);
  const expiry = state === 'pending' && status?.authorization_expires_at
    ? status.authorization_expires_at * 1000 : null;

  useEffect(() => { learn.current = onAutoLearn; }, [onAutoLearn]);
  useEffect(() => () => actionRequest.current?.abort(), []);

  const applyStatus = useCallback((result: TwinDingTalkStatus) => {
    onStatus(result);
    if (authorizationInProgress(result.authorization_state)) {
      waiting.current = result.authorization_id ?? null;
    } else {
      const wasWaiting = waiting.current;
      waiting.current = null;
      if (wasWaiting && result.connected && (!result.authorization_id || result.authorization_id === wasWaiting)) {
        learn.current();
      } else if (wasWaiting && result.authorization_state === 'idle' && !result.message) {
        setError('这次钉钉授权状态已中断，请重新连接。');
      }
    }
  }, [onStatus]);

  useEffect(() => {
    if (action) return;
    const controller = new AbortController();
    pollRequest.current = controller;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function check() {
      try {
        const result = await api.get<TwinDingTalkStatus>(
          API_PATH + '?' + params, { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        setError((current) => current === '暂时无法检查钉钉连接。' || result.connected || result.message
          ? '' : current);
        applyStatus(result);
        if (authorizationInProgress(result.authorization_state)) {
          timer = setTimeout(() => { void check(); }, 2500);
        }
      } catch {
        if (controller.signal.aborted) return;
        setError('暂时无法检查钉钉连接。');
        if (waiting.current) timer = setTimeout(() => { void check(); }, 4000);
      }
    }
    void check();
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [params, applyStatus, action, retry]);

  useEffect(() => {
    if (expiry === null) return;
    setClock(Date.now());
    const timer = setInterval(() => setClock(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [expiry]);

  async function authorize(next: 'connect' | 'confirm') {
    if (actionRequest.current) return;
    pollRequest.current?.abort();
    const controller = new AbortController();
    actionRequest.current = controller;
    setAction(next);
    setCheckedManually(false);
    setError('');
    try {
      const query = next === 'connect' ? tenant : params;
      const result = await api.postWithSignal<TwinDingTalkStatus>(
        API_PATH + '/' + next + '?' + query, {}, controller.signal,
      );
      if (controller.signal.aborted) return;
      applyStatus({ ...result, cloud: result.cloud ?? status?.cloud });
      setCheckedManually(next === 'confirm' && result.authorization_state === 'pending');
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : '钉钉授权失败，请重试。');
      }
    } finally {
      actionRequest.current = null;
      if (!controller.signal.aborted) setAction(null);
    }
  }

  const seconds = expiry === null ? 0 : Math.max(0, Math.ceil((expiry - clock) / 1000));
  const remaining = Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
  const statusLabel = action === 'confirm' ? '正在检查授权…'
    : state === 'processing' ? '正在检查组织权限…'
      : state === 'starting' || action === 'connect' ? '正在生成授权链接…'
        : state === 'pending' || documentAuthorization ? '等待授权'
          : state === 'expired' ? '链接已过期'
            : state === 'failed' ? '连接未完成'
              : status?.connected ? '已授权' : status ? '等待连接' : '检查连接中…';

  return (
    <div className="personal-twin-account grid gap-2 p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Link2 size={16} className="shrink-0 text-[#246055]" aria-hidden="true" />
          <span className="font-medium">{t('个人钉钉资料')}</span>
          <span className="min-w-0 truncate text-xs text-muted-foreground" role="status">
            {[t(statusLabel), status?.connected && status.name].filter(Boolean).join(' · ')}
          </span>
        </div>
        {verifying || documentAuthorization ? (
          <div className="flex flex-wrap gap-2">
            {(verificationUrl || documentAuthorization) && (
              <Button size="sm" variant="outline" asChild>
                <a href={verificationUrl || documentAuthorization} target="_blank" rel="noreferrer">
                  {t(verificationUrl ? '在钉钉授权' : '在钉钉允许读取文档')}
                </a>
              </Button>
            )}
            {state !== 'starting' && (
              <Button size="sm" disabled={disabled || action !== null} aria-busy={action === 'confirm'}
                onClick={() => verifying ? void authorize('confirm') : onAutoLearn()}>
                {action === 'confirm' && (
                  <LoaderCircle size={15} className="animate-spin motion-reduce:animate-none" aria-hidden="true" />
                )}
                {t(action === 'confirm' ? '正在检查…' : verifying ? '我已授权' : '继续读取')}
              </Button>
            )}
          </div>
        ) : status?.can_connect ? (
          <Button size="sm" className="personal-twin-primary" disabled={disabled || action !== null}
            onClick={() => status.connected ? onAutoLearn() : void authorize('connect')}>
            {action || reading ? (
              <LoaderCircle size={15} className="animate-spin motion-reduce:animate-none" aria-hidden="true" />
            ) : <Sparkles size={15} aria-hidden="true" />}
            {t(reading ? '正在学习钉钉资料…' : action ? '正在连接…'
              : state === 'failed' || state === 'expired' ? '重新连接钉钉'
                : !status.connected ? '连接钉钉并学习'
                  : status.cloud?.needs_connection ? '重新读取钉钉资料' : '自动学习')}
          </Button>
        ) : status && (
          <Button size="sm" variant="outline" onClick={() => setRetry((value) => value + 1)} disabled={disabled}>
            {t('重新检查')}
          </Button>
        )}
      </div>
      {state === 'pending' ? (
        <p className="m-0 text-xs leading-5 text-muted-foreground" aria-live="polite">
          {t(checkedManually
            ? '还没收到授权结果。请回到钉钉确认，StaffDeck 会继续检查。'
            : '请在钉钉选择组织并完成授权。')}
        </p>
      ) : !status?.message && (
        <p className="m-0 text-xs leading-5 text-muted-foreground">
          {t('用当前默认模型整理你近 30 天编辑过的自建钉钉文字文档。')}
        </p>
      )}
      {expiry !== null && seconds > 0 && (
        <p className="m-0 text-xs tabular-nums text-muted-foreground" role="timer">
          {t('授权链接剩余时间')} {remaining}
        </p>
      )}
      {status?.cloud?.needs_connection && !verifying && !documentAuthorization && (
        <p className="m-0 text-xs text-muted-foreground">{t('自动同步需要重新确认钉钉连接。')}</p>
      )}
      {(error || status?.message) && (
        <p className="m-0 text-xs text-destructive" role="alert">{t(error || status?.message || '')}</p>
      )}
    </div>
  );
}
