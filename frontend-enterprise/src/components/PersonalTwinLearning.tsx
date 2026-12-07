import { FileUp, Link2, LockKeyhole, UserRoundPen, X } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import type { ChangeEvent } from 'react';

import { api, ApiError, TENANT_ID } from '@/api/client';
import { Button, Input, Textarea } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';

type LocalMaterial = { name: string; text: string };
type TwinSource = { kind: 'local' | 'feishu'; title: string; url?: string | null };
type TwinWorkflow = { name: string; purpose: string; steps: string[] };
type TwinSkill = { name: string; purpose: string; instructions: string };
export type TwinLearningDraft = {
  profile: { focus: string; habits: string; review_with_owner: string };
  workflows: TwinWorkflow[];
  skills: TwinSkill[];
  sources: TwinSource[];
  based_on: string | null;
};

const MAX_FILES = 4;
const MAX_FILE_CHARACTERS = 24_000;
const LEARNING_ERRORS: Record<string, string> = {
  TWIN_MODEL_REQUIRED: '请在模型配置中启用默认模型，再读取资料。',
  TWIN_MATERIALS_REQUIRED: '请先选择本地资料或添加飞书链接。',
  TWIN_MATERIALS_TOO_LONG: '这次选的资料太长。请减少文件或飞书文档，分次同步。',
  TWIN_MATERIALS_INSUFFICIENT: '资料里还看不出你是怎么做事的。请再加一份你实际完成的工作。',
  TWIN_LEARNING_FAILED: '整理工作资料失败。请检查默认模型后重试。',
  PERSONAL_TWIN_CHANGED: '分身已在别处更新。请重新读取资料，再确认同步。',
};

export function twinLearningError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return LEARNING_ERRORS[error.code ?? ''] || error.message;
  return fallback;
}

export function twinLearningState(agent?: AgentProfileRead) {
  const state = agent?.metadata?.personal_twin_learning as {
    sources?: TwinSource[];
    synced_at?: string;
  } | undefined;
  return {
    sources: Array.isArray(state?.sources) ? state.sources : [],
    syncedAt: typeof state?.synced_at === 'string' ? state.synced_at : '',
  };
}

export default function PersonalTwinLearning({
  agent, saving, onCancel, onConfirm,
}: {
  agent?: AgentProfileRead;
  saving: boolean;
  onCancel: () => void;
  onConfirm: (name: string, draft: TwinLearningDraft) => void;
}) {
  const { t, locale } = useI18n();
  const [name, setName] = useState(agent?.name ?? '');
  const [files, setFiles] = useState<LocalMaterial[]>([]);
  const [state] = useState(() => twinLearningState(agent));
  const [links, setLinks] = useState(() => state.sources.flatMap(
    (source) => source.kind === 'feishu' && source.url ? [source.url] : [],
  ).join('\n'));
  const [draft, setDraft] = useState<TwinLearningDraft | null>(null);
  const [busy, setBusy] = useState<'reading' | 'opening' | null>(null);
  const [error, setError] = useState('');
  const fileInput = useRef<HTMLInputElement>(null);
  const generation = useRef<AbortController | null>(null);
  const urls = links.split('\n').map((url) => url.trim()).filter(Boolean);
  const canRead = files.length + urls.length > 0 && urls.length <= 4;
  const validDraft = draft && draft.profile.focus.trim() && draft.workflows.every(
    (workflow) => workflow.name.trim() && workflow.purpose.trim()
      && workflow.steps.filter((step) => step.trim()).length >= 2
      && workflow.steps.filter((step) => step.trim()).length <= 8,
  ) && draft.skills.every(
    (skill) => skill.name.trim() && skill.purpose.trim() && skill.instructions.trim(),
  );

  useEffect(() => () => generation.current?.abort(), []);

  async function openFiles(event: ChangeEvent<HTMLInputElement>) {
    const selected = Array.from(event.currentTarget.files ?? []);
    event.currentTarget.value = '';
    if (!selected.length) return;
    setError('');
    setBusy('opening');
    try {
      const next = new Map(files.map((file) => [file.name, file]));
      for (const file of selected) {
        if (!/\.(txt|md|markdown)$/i.test(file.name)) {
          throw new Error('请选择 TXT 或 Markdown 文件。');
        }
        if (file.size > MAX_FILE_CHARACTERS * 4 + 3) {
          throw new Error('每份本地资料最多 24,000 字，请选取代表性片段。');
        }
        const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()).trim();
        if (!text) throw new Error('选中的文件没有可读正文。');
        if (Array.from(text).length > MAX_FILE_CHARACTERS) {
          throw new Error('每份本地资料最多 24,000 字，请选取代表性片段。');
        }
        next.set(file.name, { name: file.name, text });
      }
      if (next.size > MAX_FILES) throw new Error('一次最多选择 4 份本地资料。');
      setFiles(Array.from(next.values()));
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '';
      setError(/^[\u3400-\u9fff]/.test(message) ? message : '读取失败，请选择 UTF-8 文本文件。');
    } finally {
      setBusy(null);
    }
  }

  async function readMaterials() {
    if (!canRead || busy) return;
    const controller = new AbortController();
    generation.current = controller;
    setBusy('reading');
    setError('');
    try {
      const query = agent ? `?agent_id=${encodeURIComponent(agent.id)}` : '';
      const result = await api.postWithSignal<TwinLearningDraft>(
        `/api/enterprise/agents/personal-twin/prepare${query}`,
        { tenant_id: agent?.tenant_id ?? TENANT_ID, files, feishu_urls: urls, locale },
        controller.signal,
      );
      if (!controller.signal.aborted) setDraft(result);
    } catch (cause) {
      if (!controller.signal.aborted) setError(twinLearningError(cause, '读取工作资料失败，请重试。'));
    } finally {
      if (!controller.signal.aborted) setBusy(null);
    }
  }

  function confirm() {
    if (!draft || !validDraft || !name.trim()) return;
    onConfirm(name.trim(), {
      ...draft,
      workflows: draft.workflows.map((workflow) => ({
        ...workflow, steps: workflow.steps.map((step) => step.trim()).filter(Boolean),
      })),
    });
  }

  const priorLocalSources = state.sources.filter((source) => source.kind === 'local');
  return (
    <div className="grid min-w-0 gap-5">
      <div className="flex flex-wrap items-start gap-3 rounded-2xl border border-[#d7e8e3] bg-[#edf7f3] p-4">
        <span className="grid size-10 shrink-0 place-items-center rounded-[10px] bg-[#164a43] text-[#e5f8f0]">
          <UserRoundPen size={20} aria-hidden="true" />
        </span>
        <div className="min-w-[180px] flex-1">
          <h3 className="m-0 text-[15px] font-semibold leading-snug text-[#173b34]">
            {t(draft ? '核对分身学到的内容' : agent ? '更新你的工作方式' : '先选择你的工作资料')}
          </h3>
          <p className="m-0 mt-1 text-sm leading-5 text-[#46665e]">
            {t(draft
              ? '确认分身需要接手的工作、做事习惯和流程。'
              : '选择你做过的项目文档、交付记录或工作手册，整理出工作画像、SOP 和技能。')}
          </p>
        </div>
        {!agent && (
          <span className="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-1 text-xs text-[#285a50]">
            <LockKeyhole size={13} aria-hidden="true" />
            {t('仅本人可用')}
          </span>
        )}
      </div>

      {draft ? (
        <>
          {!agent && (
            <label className="grid gap-2 text-sm font-medium">
              {t('分身名称')}
              <Input value={name} onChange={(event) => setName(event.target.value)} maxLength={120} />
            </label>
          )}
          <LearningReview draft={draft} onChange={setDraft} />
        </>
      ) : (
        <>
          <div className="grid gap-3 rounded-xl border bg-background p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h4 className="m-0 text-sm font-semibold">{t('本地文件')}</h4>
                <p className="m-0 mt-1 text-xs text-muted-foreground">{t('TXT 或 Markdown，最多 4 份')}</p>
              </div>
              <input
                ref={fileInput}
                type="file"
                multiple
                accept=".txt,.md,.markdown"
                onChange={(event) => void openFiles(event)}
                hidden
              />
              <Button size="sm" variant="outline" disabled={!!busy} onClick={() => fileInput.current?.click()}>
                <FileUp size={16} aria-hidden="true" />
                {t('选择文件')}
              </Button>
            </div>
            {files.length > 0 && (
              <ul className="m-0 grid list-none gap-1 p-0">
                {files.map((file) => (
                  <li key={file.name} className="flex min-w-0 items-center justify-between gap-2 rounded-lg bg-muted/70 px-3">
                    <span className="truncate text-sm">{file.name}</span>
                    <Button
                      size="icon-sm"
                      variant="ghost"
                      disabled={!!busy}
                      aria-label={`${t('移除')} ${file.name}`}
                      onClick={() => setFiles((current) => current.filter((item) => item !== file))}
                    >
                      <X size={15} aria-hidden="true" />
                    </Button>
                  </li>
                ))}
              </ul>
            )}
            {files.length === 0 && priorLocalSources.length > 0 && (
              <p className="m-0 text-xs leading-5 text-muted-foreground">
                {t('如要同步本地资料，请选择更新后的文件。上次读取了')}
                {priorLocalSources.map((source) => source.title).join(' · ')}
              </p>
            )}
          </div>

          <label className="grid gap-2 text-sm font-medium">
            <span className="flex items-center gap-2"><Link2 size={16} aria-hidden="true" />{t('飞书文档链接')}</span>
            <Textarea
              rows={2}
              value={links}
              disabled={!!busy}
              onChange={(event) => setLinks(event.target.value)}
              placeholder={t('每行一个链接，最多 4 篇')}
            />
            <span className="text-xs font-normal text-muted-foreground">
              {t('使用你在 StaffDeck 授权的飞书账号读取。生成时会用当前默认模型处理所选资料。')}
            </span>
          </label>
          {urls.length > 4 && <p role="alert" className="m-0 text-sm text-destructive">{t('一次最多选择 4 篇飞书文档。')}</p>}
        </>
      )}
      {error && <p role="alert" className="m-0 rounded-lg bg-red-50 px-3 py-2 text-sm text-red-900">{t(error)}</p>}
      <div className="flex flex-wrap justify-end gap-2 border-t pt-4">
        <Button variant="outline" disabled={saving} onClick={onCancel}>{t('取消')}</Button>
        {draft ? (
          <>
            <Button variant="outline" disabled={saving} onClick={() => { setError(''); setDraft(null); }}>
              {t('返回资料')}
            </Button>
            <Button
              className="bg-[#164a43] text-white hover:bg-[#226055]"
              disabled={saving || !validDraft || !name.trim()}
              onClick={confirm}
            >
              {t(saving ? '保存中…' : agent ? '确认同步' : '创建个人分身')}
            </Button>
          </>
        ) : (
          <Button className="bg-[#164a43] text-white hover:bg-[#226055]" disabled={!canRead || !!busy} onClick={() => void readMaterials()}>
            {t(busy === 'reading' ? '正在读取资料并整理…' : '读取工作资料')}
          </Button>
        )}
      </div>
    </div>
  );
}

function LearningReview({
  draft, onChange,
}: {
  draft: TwinLearningDraft;
  onChange: (draft: TwinLearningDraft) => void;
}) {
  const { t } = useI18n();
  const profileFields = [
    ['focus', '主要负责的工作'],
    ['habits', '做事和沟通习惯'],
    ['review_with_owner', '需要本人确认的情况'],
  ] as const;
  return (
    <div className="grid min-w-0 gap-4">
      <fieldset className="grid gap-3 rounded-xl border px-4 pb-4 pt-2">
        <legend className="px-1 text-sm font-semibold text-[#164a43]">{t('工作画像')}</legend>
        {profileFields.map(([field, label]) => (
          <label key={field} className="grid gap-1.5 text-sm font-medium">
            {t(label)}
            <Textarea
              rows={2}
              value={draft.profile[field]}
              maxLength={2000}
              onChange={(event) => onChange({ ...draft, profile: { ...draft.profile, [field]: event.target.value } })}
            />
          </label>
        ))}
      </fieldset>
      <section aria-label="SOP" className="grid gap-2">
        <h4 className="m-0 text-sm font-semibold">{t('可复用的 SOP')}</h4>
        {draft.workflows.length === 0 && <p className="m-0 text-xs text-muted-foreground">{t('资料里暂未发现可复用的工作流程。')}</p>}
        {draft.workflows.map((workflow, index) => (
          <LearnedArtifact
            key={index}
            name={workflow.name}
            purpose={workflow.purpose}
            instructions={workflow.steps.join('\n')}
            instructionsLabel="流程步骤（每行一步，2–8 步）"
            onChange={(name, purpose, instructions) => onChange({
              ...draft,
              workflows: draft.workflows.map((item, i) => (
                i === index ? { name, purpose, steps: instructions.split('\n') } : item
              )),
            })}
            onRemove={() => onChange({ ...draft, workflows: draft.workflows.filter((_, i) => i !== index) })}
          />
        ))}
      </section>
      <section aria-label={t('技能')} className="grid gap-2">
        <h4 className="m-0 text-sm font-semibold">{t('可复用的技能')}</h4>
        {draft.skills.length === 0 && <p className="m-0 text-xs text-muted-foreground">{t('资料里暂未发现可复用的模板或方法。')}</p>}
        {draft.skills.map((skill, index) => (
          <LearnedArtifact
            key={index}
            {...skill}
            instructionsLabel="技能说明"
            onChange={(name, purpose, instructions) => onChange({
              ...draft,
              skills: draft.skills.map((item, i) => i === index ? { name, purpose, instructions } : item),
            })}
            onRemove={() => onChange({ ...draft, skills: draft.skills.filter((_, i) => i !== index) })}
          />
        ))}
      </section>
    </div>
  );
}

function LearnedArtifact({
  name, purpose, instructions, instructionsLabel, onChange, onRemove,
}: {
  name: string;
  purpose: string;
  instructions: string;
  instructionsLabel: string;
  onChange: (name: string, purpose: string, instructions: string) => void;
  onRemove: () => void;
}) {
  const { t } = useI18n();
  return (
    <details className="min-w-0 rounded-xl border bg-background px-4 py-3">
      <summary className="cursor-pointer text-sm font-medium">{name || t('未命名')}</summary>
      <div className="mt-3 grid gap-2">
        <label className="grid gap-1 text-xs">{t('名称')}
          <Input maxLength={160} value={name} onChange={(event) => onChange(event.target.value, purpose, instructions)} />
        </label>
        <label className="grid gap-1 text-xs">{t('适用场景')}
          <Textarea rows={2} maxLength={2000} value={purpose} onChange={(event) => onChange(name, event.target.value, instructions)} />
        </label>
        <label className="grid gap-1 text-xs">{t(instructionsLabel)}
          <Textarea rows={4} value={instructions} onChange={(event) => onChange(name, purpose, event.target.value)} />
        </label>
        <Button className="justify-self-end" variant="ghost" size="sm" onClick={onRemove}>{t('移除此项')}</Button>
      </div>
    </details>
  );
}
