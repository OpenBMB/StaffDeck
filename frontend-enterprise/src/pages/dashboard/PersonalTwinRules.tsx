import { FileUp, Sparkles } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { ChangeEvent } from 'react';

import { api, ApiError } from '@/api/client';
import {
  Button, Dialog, DialogClose, DialogContent, DialogDescription, DialogHeader,
  DialogTitle, Textarea, notify,
} from '@/components/ui';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';

const SAMPLE_LIMIT = 12_000;
const RULE_ERRORS: Record<string, string> = {
  PERSONAL_TWIN_MODEL_UNAVAILABLE: '请在模型配置中设置一个可用的默认模型，再生成草稿。',
  PERSONAL_TWIN_DRAFT_FAILED: '生成草稿失败。请检查默认模型是否可用，再重试。',
  PERSONA_RULES_CHANGED: '做事规则已在另一处更新。请复制草稿，重新打开后再合并保存。',
};

export default function PersonalTwinRules({
  agent, onSaved,
}: {
  agent: AgentProfileRead;
  onSaved: (agent: AgentProfileRead) => void;
}) {
  const { t } = useI18n();
  const [entry, setEntry] = useState<'saved' | 'samples' | null>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);

  return (
    <Dialog open={entry !== null} onOpenChange={(open) => { if (!open) setEntry(null); }}>
      <section className="my-5 flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-[#d7e8e3] bg-[#edf7f3] px-5 py-4">
        <div className="flex min-w-0 items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-[10px] bg-[#164a43] text-[#e5f8f0]">
            <Sparkles size={19} aria-hidden="true" />
          </span>
          <div>
            <h3 className="m-0 text-[15px] font-semibold text-[#173b34]">{t('我的做事规则')}</h3>
            <p className="m-0 mt-1 text-sm leading-5 text-[#46665e]">
              {t('用你写过的周报、回复或交接记录，教分身按你的方式做事。')}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" onClick={(event) => {
            trigger.current = event.currentTarget;
            setEntry('saved');
          }}>
            {t('查看规则')}
          </Button>
          <Button className="bg-[#164a43] text-white hover:bg-[#226055]" onClick={(event) => {
            trigger.current = event.currentTarget;
            setEntry('samples');
          }}>
            {t('从工作样例提炼')}
          </Button>
        </div>
      </section>
      {entry && (
        <RulesDialog
          agent={agent}
          entry={entry}
          onClose={() => setEntry(null)}
          onFocusReturn={() => trigger.current?.focus()}
          onSaved={(saved) => {
            onSaved(saved);
            setEntry(null);
          }}
        />
      )}
    </Dialog>
  );
}

function RulesDialog({
  agent, entry, onClose, onFocusReturn, onSaved,
}: {
  agent: AgentProfileRead;
  entry: 'saved' | 'samples';
  onClose: () => void;
  onFocusReturn: () => void;
  onSaved: (agent: AgentProfileRead) => void;
}) {
  const { t, locale } = useI18n();
  const path = `/api/enterprise/agents/${encodeURIComponent(agent.id)}`;
  const tenantId = agent.tenant_id;
  const [profile, setProfile] = useState<AgentProfileRead | null>(null);
  const [samples, setSamples] = useState('');
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState<'importing' | 'generating' | 'saving' | null>(null);
  const [error, setError] = useState('');
  const [viewSaved, setViewSaved] = useState(entry === 'saved');
  const fileInput = useRef<HTMLInputElement>(null);
  const lifetime = useRef<AbortController | null>(null);
  const length = Array.from(samples.trim()).length;
  const tooLong = length > SAMPLE_LIMIT;

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    api.get<AgentProfileRead>(`${path}?tenant_id=${encodeURIComponent(tenantId)}`, { signal: controller.signal })
      .then((detail) => {
        if (!controller.signal.aborted) setProfile(detail);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError('读取分身档案失败。请关闭后重新打开。');
      });
    return () => controller.abort();
  }, [path, tenantId]);

  async function importFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = '';
    if (!file) return;
    setError('');
    if (file.size > SAMPLE_LIMIT * 4 + 3) {
      setError('文本文件太长。请粘贴其中最能体现你做事方式的片段。');
      return;
    }
    setBusy('importing');
    try {
      const content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()).trim();
      if (!content || !/\.(txt|md|markdown)$/i.test(file.name)) {
        setError('请选择有内容的 UTF-8 文本或 Markdown 文件。');
        return;
      }
      const combined = [samples.trim(), content].filter(Boolean).join('\n\n');
      if (Array.from(combined).length > SAMPLE_LIMIT) {
        setError('文本文件太长。请粘贴其中最能体现你做事方式的片段。');
        return;
      }
      setSamples(combined);
    } catch {
      setError('读取文本文件失败。可以打开文件后复制内容。');
    } finally {
      setBusy(null);
    }
  }

  async function generate() {
    if (!profile || !length || tooLong || busy) return;
    const signal = lifetime.current?.signal;
    setError('');
    setBusy('generating');
    try {
      const { rules } = await api.postWithSignal<{ rules: string[] }>(
        `${path}/personal-twin/rule-draft`, { tenant_id: tenantId, samples: samples.trim(), locale }, signal,
      );
      if (signal?.aborted) return;
      if (rules.length === 0) {
        setError('这份样例还看不出可复用的做法。补一两份写过的成品，或加上你当时的处理步骤。');
        return;
      }
      const suggestedRules = rules.map((rule) => `- ${rule}`).join('\n');
      setDraft([profile.persona_prompt?.trim(), suggestedRules].filter(Boolean).join('\n\n'));
    } catch (cause) {
      if (!signal?.aborted) {
        setError(cause instanceof ApiError && RULE_ERRORS[cause.code ?? '']
          || '生成草稿失败。请检查默认模型是否可用，再重试。');
      }
    } finally {
      if (!signal?.aborted) setBusy(null);
    }
  }

  async function save() {
    const rules = draft?.trim();
    if (!profile || !rules || busy) return;
    setError('');
    setBusy('saving');
    try {
      const saved = await api.put<AgentProfileRead>(path, {
        tenant_id: tenantId,
        persona_prompt: rules,
        expected_persona_prompt: profile.persona_prompt ?? null,
      });
      notify.success(t('做事规则已保存'));
      onSaved(saved);
    } catch (cause) {
      setError(cause instanceof ApiError && RULE_ERRORS[cause.code ?? ''] || '保存规则失败，请重试。');
    } finally {
      setBusy(null);
    }
  }

  return (
    <DialogContent
      className="max-h-[calc(100dvh-2rem)] max-w-[calc(100%-2rem)] gap-5 overflow-y-auto p-6 sm:max-w-[620px]"
      showCloseButton={busy !== 'saving'}
      onCloseAutoFocus={(event) => {
        event.preventDefault();
        onFocusReturn();
      }}
      onInteractOutside={(event) => event.preventDefault()}
      onEscapeKeyDown={() => {
        if (busy !== 'saving') onClose();
      }}
    >
      <DialogHeader className="pr-6">
        <DialogTitle className="text-lg font-semibold">
          {t(viewSaved ? '已保存的做事规则' : draft === null ? '从工作样例提炼' : '确认做事规则')}
        </DialogTitle>
        <DialogDescription className="leading-6">
          {t(viewSaved ? '分身会在对话中参考这些规则。' : draft === null
            ? '选几段你自己写过的内容。分身会从中找出你的做事顺序、判断标准和表达习惯。'
            : '核对并编辑下面的规则。保存后，分身会在之后的对话中使用这版规则。')}
        </DialogDescription>
      </DialogHeader>

      {viewSaved ? (
        <div aria-live="polite" className="max-h-64 overflow-y-auto whitespace-pre-wrap rounded-xl bg-[#edf7f3] p-4 text-sm leading-6 text-[#173b34]">
          {profile
            ? profile.persona_prompt?.trim() || t('还没有保存做事规则。')
            : error ? null : t('读取规则中…')}
        </div>
      ) : draft === null ? (
        <div className="grid gap-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <label htmlFor="twin-work-samples" className="font-semibold">{t('工作样例')}</label>
            <input
              type="file"
              ref={fileInput}
              accept=".txt,.md,.markdown"
              onChange={(event) => void importFile(event)}
              hidden
            />
            <Button variant="outline" size="sm" onClick={() => fileInput.current?.click()} disabled={!!busy}>
              <FileUp size={15} aria-hidden="true" />
              {t('导入文本文件')}
            </Button>
          </div>
          <Textarea
            id="twin-work-samples"
            rows={7}
            value={samples}
            disabled={!!busy}
            aria-invalid={tooLong || undefined}
            aria-describedby="twin-sample-usage"
            placeholder={t('粘贴周报、回复、交接记录，或者写下你当时是怎么处理的。')}
            onChange={(event) => setSamples(event.target.value)}
          />
          <div id="twin-sample-usage" className="flex flex-wrap justify-between gap-x-3 text-xs leading-5 text-muted-foreground">
            <span>{t('生成时会将样例发给当前默认模型。')}</span>
            <span className={tooLong ? 'font-medium text-destructive' : ''}>
              {t('{count} / {limit} 字', { count: length, limit: SAMPLE_LIMIT })}
            </span>
          </div>
        </div>
      ) : (
        <div className="grid gap-2">
          <label htmlFor="twin-review-rules" className="font-semibold">{t('规则草稿')}</label>
          {profile?.persona_prompt?.trim() && (
            <p className="m-0 text-xs text-muted-foreground">{t('新规则已附在原有规则后面。')}</p>
          )}
          <Textarea
            id="twin-review-rules"
            autoFocus
            rows={8}
            value={draft}
            disabled={busy === 'saving'}
            onChange={(event) => setDraft(event.target.value)}
          />
        </div>
      )}

      {error && <p role="alert" className="m-0 rounded-lg bg-red-50 px-3 py-2 text-sm text-red-900">{t(error)}</p>}
      <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
        {viewSaved ? (
          <>
            <DialogClose asChild><Button variant="outline">{t('关闭')}</Button></DialogClose>
            <Button onClick={() => setViewSaved(false)}>{t('从工作样例提炼')}</Button>
          </>
        ) : draft === null ? (
          <>
            <DialogClose asChild><Button variant="outline">{t('取消')}</Button></DialogClose>
            <Button onClick={() => void generate()} disabled={!profile || !length || tooLong || !!busy}>
              {t(busy === 'generating' ? '正在生成草稿…' : '生成规则草稿')}
            </Button>
          </>
        ) : (
          <>
            <Button
              variant="outline"
              onClick={() => { setError(''); setDraft(null); }}
              disabled={busy === 'saving'}
            >
              {t('返回工作样例')}
            </Button>
            <Button onClick={() => void save()} disabled={!draft.trim() || !!busy}>
              {t(busy === 'saving' ? '保存中…' : '保存做事规则')}
            </Button>
          </>
        )}
      </div>
    </DialogContent>
  );
}
