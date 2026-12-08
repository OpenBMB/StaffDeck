import { ArrowRight, Check, ChevronDown, FileText, FileUp, Link2, LoaderCircle, NotebookPen, UserRoundPen, X } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ChangeEvent } from 'react';

import { api, ApiError, TENANT_ID } from '@/api/client';
import { Button, Input, Switch, Textarea } from '@/components/ui';
import { useI18n } from '@/i18n';
import type { AgentProfileRead } from '@/types';
import TwinDingTalkConnection, {
  dingTalkDocumentAuthorization, type TwinDingTalkStatus,
} from './TwinDingTalkConnection';
import TwinFeishuConnection, { type TwinFeishuStatus } from './TwinFeishuConnection';
import './personal-twin.css';

type LocalMaterial = { name: string; text: string };
type CloudProvider = 'feishu' | 'dingtalk';
type TwinSource = { kind: 'local' | CloudProvider; title: string; url?: string | null; revision?: string | null };
type TwinWorkflow = { name: string; purpose: string; steps: string[] };
type TwinSkill = { name: string; purpose: string; instructions: string };
export type TwinLearningDraft = {
  profile: { focus: string; habits: string; review_with_owner: string };
  workflows: TwinWorkflow[];
  skills: TwinSkill[];
  sources: TwinSource[];
  based_on: string | null;
  auto_sync_cloud?: boolean;
  cloud_provider?: CloudProvider | null;
  discover_feishu?: boolean;
};

const MAX_FILE_CHARACTERS = 262_144;
const LEARNING_ERRORS: Record<string, string> = {
  TWIN_MODEL_REQUIRED: '请在模型配置中启用默认模型，再读取资料。',
  TWIN_MATERIALS_REQUIRED: '请先选择本地资料或添加飞书链接。',
  TWIN_FEISHU_CONNECTION_REQUIRED: '请先连接个人飞书，再开启自动同步。',
  TWIN_FEISHU_DISCOVERY_REQUIRED: '请授权查找飞书文档后再自动学习。',
  TWIN_FEISHU_DISCOVERY_FAILED: '暂时无法查找近期飞书文档，请重试。',
  TWIN_FEISHU_NO_WORK_DOCUMENTS: '近 30 天没有找到可读取的自建飞书文档。也可以添加文件或指定链接。',
  TWIN_DINGTALK_CONNECTION_REQUIRED: '请先连接个人钉钉账号。',
  TWIN_DINGTALK_NO_WORK_DOCUMENTS: '近 30 天没有找到可读取的自建钉钉文字文档。也可以添加本地文件。',
  TWIN_CLOUD_SOURCES_REQUIRED: '请先保存要同步的云文档。',
  TWIN_MATERIALS_INSUFFICIENT: '资料里还看不出你是怎么做事的。请再加一份你实际完成的工作。',
  TWIN_LEARNING_FAILED: '整理工作资料失败。请检查默认模型后重试。',
  PERSONAL_TWIN_CHANGED: '分身已在别处更新。请重新读取资料，再确认同步。',
  PERSONAL_TWIN_ALREADY_EXISTS: '每个账号只能创建一个个人分身。',
};

export function twinLearningError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) return LEARNING_ERRORS[error.code ?? ''] || error.message;
  return fallback;
}

export function twinLearningState(agent?: AgentProfileRead) {
  const state = agent?.metadata?.personal_twin_learning as {
    sources?: TwinSource[];
    synced_at?: string;
    auto_sync_cloud?: boolean;
    cloud_provider?: CloudProvider | null;
    discover_feishu?: boolean;
  } | undefined;
  const sources = Array.isArray(state?.sources) ? state.sources : [];
  const cloudKind = sources.find((source) => source.url)?.kind;
  return {
    sources,
    provider: state?.cloud_provider ?? (cloudKind === 'feishu' || cloudKind === 'dingtalk' ? cloudKind : undefined),
    syncedAt: typeof state?.synced_at === 'string' ? state.synced_at : '',
    autoSyncCloud: state?.auto_sync_cloud === true,
    discoversFeishu: state?.discover_feishu === true,
  };
}

function parseFeishuLinks(text: string): string[] | null {
  try {
    return text.split(/\s+/).filter(Boolean).map((link) => {
      const url = new URL(link);
      if (url.protocol !== 'https:' || url.port || url.username || url.password
          || !/(^|\.)(feishu\.cn|larksuite\.com)$/.test(url.hostname)
          || !/^\/(docx|wiki)\/[A-Za-z0-9]{8,128}\/?$/.test(url.pathname)) {
        throw new Error('Invalid Feishu document link');
      }
      return url.origin + url.pathname.replace(/\/$/, '');
    });
  } catch {
    return null;
  }
}

export default function PersonalTwinLearning({
  agent, saving, onCancel, onConfirm, onExistingTwin,
}: {
  agent?: AgentProfileRead;
  saving: boolean;
  onCancel: () => void;
  onConfirm: (name: string, draft: TwinLearningDraft) => void;
  onExistingTwin?: () => void;
}) {
  const { t, locale } = useI18n();
  const [name, setName] = useState(agent?.name ?? '');
  const [files, setFiles] = useState<LocalMaterial[]>([]);
  const [state] = useState(() => twinLearningState(agent));
  const [links, setLinks] = useState(() => state.sources.flatMap(
    (source) => source.kind === 'feishu' && source.url ? [source.url] : [],
  ));
  const [retained, setRetained] = useState(() => state.sources.filter((source) => source.kind === 'local'));
  const [provider, setProvider] = useState<CloudProvider>(state.provider ?? 'feishu');
  const [feishu, setFeishu] = useState<TwinFeishuStatus | null>(null);
  const [dingtalk, setDingTalk] = useState<TwinDingTalkStatus | null>(null);
  const [dingDocumentAuthorization, setDingDocumentAuthorization] = useState('');
  const connection = provider === 'dingtalk' ? dingtalk : feishu;
  const [autoSyncCloud, setAutoSyncCloud] = useState(state.autoSyncCloud);
  const [addingLinks, setLinkEditorOpen] = useState(false);
  const [linkInput, setLinkInput] = useState('');
  const [draft, setDraft] = useState<TwinLearningDraft | null>(null);
  const [busy, setBusy] = useState<'reading' | 'discovering' | 'opening' | 'cloud' | null>(null);
  const [error, setError] = useState('');
  const fileInput = useRef<HTMLInputElement>(null);
  const generation = useRef<AbortController | null>(null);
  const pendingLinks = addingLinks ? parseFeishuLinks(linkInput) : [];
  const canRead = pendingLinks !== null && files.length + links.length + pendingLinks.length > 0;
  const validDraft = draft && draft.profile.focus.trim() && draft.workflows.every(
    (workflow) => workflow.name.trim() && workflow.purpose.trim()
      && workflow.steps.filter((step) => step.trim()).length >= 2
      && workflow.steps.filter((step) => step.trim()).length <= 8,
  ) && draft.skills.every(
    (skill) => skill.name.trim() && skill.purpose.trim() && skill.instructions.trim(),
  );

  useEffect(() => () => generation.current?.abort(), []);
  const updateFeishuStatus = useCallback((status: TwinFeishuStatus) => {
    setFeishu(status);
    if (status.cloud) setAutoSyncCloud(status.cloud.enabled);
  }, []);
  const updateDingTalkStatus = useCallback((status: TwinDingTalkStatus) => {
    setDingTalk(status);
    if (status.cloud) setAutoSyncCloud(status.cloud.enabled);
  }, []);

  function selectProvider(next: CloudProvider) {
    setProvider(next);
    setError('');
    setLinkEditorOpen(false);
    setDingDocumentAuthorization('');
  }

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
          throw new Error('这个文件太长，请拆成较小的文本文件。');
        }
        const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()).trim();
        if (!text) throw new Error('选中的文件没有可读正文。');
        if (Array.from(text).length > MAX_FILE_CHARACTERS) {
          throw new Error('这个文件太长，请拆成较小的文本文件。');
        }
        next.set(file.name, { name: file.name, text });
      }
      setFiles(Array.from(next.values()));
    } catch (cause) {
      const message = cause instanceof Error ? cause.message : '';
      setError(/^[\u3400-\u9fff]/.test(message) ? message : '读取失败，请选择 UTF-8 文本文件。');
    } finally {
      setBusy(null);
    }
  }

  function addLinks() {
    if (!pendingLinks?.length) return;
    setError('');
    setLinks((current) => Array.from(new Set([...current, ...pendingLinks])));
    setLinkInput('');
    setLinkEditorOpen(false);
  }

  async function toggleCloudSync(next: boolean) {
    setError('');
    const savedUrls = state.sources.flatMap((source) => source.url ? [source.url] : []);
    const usingSavedLinks = provider === 'dingtalk' ? state.provider === 'dingtalk'
      : savedUrls.length === links.length && links.every((url) => savedUrls.includes(url));
    if (!agent || (next && !usingSavedLinks)) {
      setAutoSyncCloud(next);
      return;
    }
    setBusy('cloud');
    try {
      const cloud = await api.put<NonNullable<TwinFeishuStatus['cloud']>>(
        `/api/enterprise/agents/${encodeURIComponent(agent.id)}/personal-twin/cloud`,
        { tenant_id: agent.tenant_id, enabled: next },
      );
      setAutoSyncCloud(cloud.enabled);
      if (provider === 'dingtalk') setDingTalk((current) => current ? { ...current, cloud } : current);
      else setFeishu((current) => current ? { ...current, cloud } : current);
    } catch (cause) {
      setError(twinLearningError(cause, '保存云文档同步设置失败，请重试。'));
    } finally {
      setBusy(null);
    }
  }

  async function readMaterials(discover = false) {
    if (busy || (!discover && !canRead)) return;
    const useDingtalk = provider === 'dingtalk' && (discover || state.provider === 'dingtalk');
    const enteredLinks = discover || provider === 'dingtalk' ? [] : pendingLinks ?? [];
    const urls = provider === 'feishu' ? Array.from(new Set([...links, ...enteredLinks])) : [];
    if (enteredLinks.length) {
      setLinks(urls);
      setLinkInput('');
      setLinkEditorOpen(false);
    }
    const controller = new AbortController();
    generation.current = controller;
    setBusy(discover ? 'discovering' : 'reading');
    setError('');
    setDingDocumentAuthorization('');
    try {
      const query = agent ? `?agent_id=${encodeURIComponent(agent.id)}` : '';
      const result = await api.postWithSignal<TwinLearningDraft>(
        `/api/enterprise/agents/personal-twin/prepare${query}`,
        {
          tenant_id: agent?.tenant_id ?? TENANT_ID,
          files,
          feishu_urls: urls,
          retained_local_titles: retained.map((source) => source.title),
          auto_sync_cloud: autoSyncCloud || (discover && (useDingtalk
            ? state.provider !== 'dingtalk' : !state.discoversFeishu)),
          ...(useDingtalk ? { cloud_provider: 'dingtalk' } : discover ? { discover_feishu: true } : {}),
          locale,
        },
        controller.signal,
      );
      if (!controller.signal.aborted) setDraft(result);
    } catch (cause) {
      if (!controller.signal.aborted) {
        const authorization = useDingtalk ? dingTalkDocumentAuthorization(cause) : '';
        if (authorization) setDingDocumentAuthorization(authorization);
        else setError(twinLearningError(cause, '读取工作资料失败，请重试。'));
        if (cause instanceof ApiError && cause.code === 'PERSONAL_TWIN_ALREADY_EXISTS') {
          onExistingTwin?.();
        }
      }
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

  const localNames = new Set(files.map((file) => file.name));
  const savedCloudSources = new Map(state.sources.map((source) => [source.url, source]));
  const cloudUrls = provider === 'dingtalk'
    ? state.sources.flatMap((source) => source.kind === 'dingtalk' && source.url ? [source.url] : [])
    : links;
  const rows = [
    ...retained.filter((source) => !localNames.has(source.title)).map((source) => ({
      key: `retained:${source.title}`, title: source.title,
      hint: '已导入', cloud: false,
      remove: () => setRetained((current) => current.filter((item) => item !== source)),
    })),
    ...files.map((file) => ({
      key: `file:${file.name}`, title: file.name, hint: '', cloud: false,
      remove: () => {
        setFiles((current) => current.filter((item) => item !== file));
        setRetained((current) => current.filter((item) => item.title !== file.name));
      },
    })),
    ...cloudUrls.map((url) => {
      const saved = savedCloudSources.get(url);
      const latest = connection?.cloud?.documents[url];
      const changed = latest?.revision && saved && latest.revision !== saved.revision;
      return {
        key: url, title: saved?.title ?? url, cloud: true,
        hint: latest?.available === false ? '暂时无法读取' : changed ? '云端有更新' : '',
        remove: provider === 'feishu' ? () => setLinks((current) => current.filter((item) => item !== url)) : undefined,
      };
    }),
  ];
  const pendingUpdate = connection?.cloud?.learning_draft;
  const automaticUpdateLabel = provider === 'dingtalk' ? '自动学习钉钉更新' : '自动学习飞书更新';
  return (
    <div className="grid min-w-0 gap-4">
      <div className="personal-twin-intro">
        <span className="personal-twin-intro-mark">
          <UserRoundPen size={20} aria-hidden="true" />
        </span>
        <div className="min-w-0">
          <h3>
            {t(draft ? '核对分身学到的内容' : '学习你的工作方式')}
          </h3>
          <p>
            {t(draft
              ? '确认分身需要接手的工作、做事习惯和流程。'
              : '从飞书、钉钉或本地资料提炼工作画像、SOP 和技能。')}
          </p>
        </div>
      </div>

      {draft ? (
        <>
          {!agent && (
            <label className="personal-twin-sources grid gap-2 px-4 py-3 text-sm font-medium">
              {t('分身名称')}
              <Input value={name} onChange={(event) => setName(event.target.value)} maxLength={120} />
            </label>
          )}
          <LearningReview draft={draft} onChange={setDraft} />
          <details className="personal-twin-artifact">
            <summary className="text-sm font-medium">
              <span>{t('资料来源')} <span className="personal-twin-source-count">{draft.sources.length}</span></span>
              <ChevronDown className="personal-twin-artifact-chevron text-muted-foreground" size={15} aria-hidden="true" />
            </summary>
            <ul className="mt-2 grid max-h-40 list-none gap-1 overflow-y-auto p-0 text-xs text-muted-foreground">
              {draft.sources.map((source, index) => (
                <li key={`${source.url ?? source.title}:${index}`} className="break-words">{source.title}</li>
              ))}
            </ul>
          </details>
          {(draft.discover_feishu || draft.cloud_provider === 'dingtalk') && (
            <div className="personal-twin-learning-setting">
              <div>
                <p className="m-0 font-medium">{t(automaticUpdateLabel)}</p>
                <p className="m-0 mt-1 text-xs text-muted-foreground">{t('有新内容时自动整理成待确认的更新。')}</p>
              </div>
              <Switch
                checked={draft.auto_sync_cloud === true}
                disabled={saving}
                onCheckedChange={(enabled) => setDraft({ ...draft, auto_sync_cloud: enabled })}
                aria-label={t(automaticUpdateLabel)}
              />
            </div>
          )}
        </>
      ) : (
        <>
          <section aria-label={t('工作资料')} className="personal-twin-sources">
            <div className="personal-twin-sources-header">
              <h4>
                {t('工作资料')}
                {rows.length > 0 && <span className="personal-twin-source-count">{rows.length}</span>}
              </h4>
              <input
                ref={fileInput}
                type="file"
                multiple
                accept=".txt,.md,.markdown"
                onChange={(event) => void openFiles(event)}
                hidden
              />
              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" variant="ghost" disabled={!!busy} onClick={() => fileInput.current?.click()}>
                  <FileUp size={16} aria-hidden="true" />
                  {t('添加文件')}
                </Button>
                {provider === 'feishu' && <Button
                  size="sm" variant="ghost" disabled={!!busy} aria-expanded={addingLinks}
                  onClick={() => setLinkEditorOpen(!addingLinks)}
                >
                  <Link2 size={16} aria-hidden="true" />
                  {t('指定链接')}
                </Button>}
              </div>
            </div>
            <div className="personal-twin-sources-body">
              {!state.provider && (
                <fieldset className="personal-twin-providers" disabled={!!busy}>
                  <legend>{t('云文档来源')}</legend>
                  <label>
                    <input type="radio" name="twin-cloud-provider" checked={provider === 'feishu'}
                      onChange={() => selectProvider('feishu')} />
                    <span className="personal-twin-provider-option">
                      <FileText size={17} aria-hidden="true" />
                      <span>{t('飞书')}</span>
                      <Check size={15} className="personal-twin-provider-check" aria-hidden="true" />
                    </span>
                  </label>
                  <label>
                    <input type="radio" name="twin-cloud-provider" checked={provider === 'dingtalk'}
                      onChange={() => selectProvider('dingtalk')} />
                    <span className="personal-twin-provider-option">
                      <NotebookPen size={17} aria-hidden="true" />
                      <span>{t('钉钉')}</span>
                      <Check size={15} className="personal-twin-provider-check" aria-hidden="true" />
                    </span>
                  </label>
                </fieldset>
              )}
              {provider === 'dingtalk' ? (
                <TwinDingTalkConnection
                  tenantId={agent?.tenant_id ?? TENANT_ID}
                  agentId={agent?.id}
                  status={dingtalk}
                  onStatus={updateDingTalkStatus}
                  disabled={!!busy}
                  onAutoLearn={() => void readMaterials(true)}
                  reading={busy === 'discovering'}
                  documentAuthorization={dingDocumentAuthorization}
                />
              ) : (
                <TwinFeishuConnection
                  tenantId={agent?.tenant_id ?? TENANT_ID}
                  agentId={agent?.id}
                  status={feishu}
                  onStatus={updateFeishuStatus}
                  disabled={!!busy}
                  onAutoLearn={() => void readMaterials(true)}
                  reading={busy === 'discovering'}
                  manualLinks={addingLinks || links.length > 0}
                />
              )}
              {pendingUpdate && (
                <div className="personal-twin-learning-setting">
                  <span className="font-medium">{t(provider === 'dingtalk' ? '钉钉资料有待确认的更新' : '飞书资料有待确认的更新')}</span>
                  <Button size="sm" variant="outline" disabled={!!busy} onClick={() => setDraft(pendingUpdate)}>
                    {t('核对更新')}
                  </Button>
                </div>
              )}
              {addingLinks && (
                <div className="personal-twin-link-editor grid gap-2 p-3">
                  <Textarea
                    rows={2} aria-label={t('飞书文档链接')} value={linkInput}
                    aria-invalid={pendingLinks === null || undefined}
                    aria-describedby={pendingLinks === null ? 'twin-feishu-link-error' : undefined}
                    placeholder={t('粘贴飞书链接，一行一个')}
                    onChange={(event) => setLinkInput(event.target.value)} autoFocus
                  />
                  {pendingLinks === null && (
                    <p id="twin-feishu-link-error" className="m-0 text-xs text-destructive">
                      {t('请添加飞书云文档或知识库链接。')}
                    </p>
                  )}
                  <Button
                    size="sm" variant="outline" className="justify-self-end"
                    disabled={!pendingLinks?.length || !!busy}
                    onClick={addLinks}
                  >
                    {t('添加到清单')}
                  </Button>
                </div>
              )}
              {rows.length > 0 ? (
                <ul className="personal-twin-source-list">
                  {rows.map((row) => (
                    <li key={row.key} className="flex min-w-0 items-center gap-2 px-3 py-1.5">
                      {row.cloud ? <Link2 size={15} className="shrink-0 text-muted-foreground" aria-hidden="true" />
                        : <FileText size={15} className="shrink-0 text-muted-foreground" aria-hidden="true" />}
                      <span className="min-w-0 flex-1 truncate text-sm" title={row.title}>{row.title}</span>
                      {row.hint && <span className="text-xs text-muted-foreground">{t(row.hint)}</span>}
                      {row.remove && <Button
                        size="icon-sm"
                        variant="ghost"
                        disabled={!!busy}
                        aria-label={`${t('移除')} ${row.title}`}
                        onClick={row.remove}
                      >
                        <X size={15} aria-hidden="true" />
                      </Button>}
                    </li>
                  ))}
                </ul>
              ) : null}
              {(cloudUrls.length > 0 || autoSyncCloud) && (
                <div className="flex items-center justify-between gap-3 border-t pt-3">
                  <div className="min-w-0">
                    <p className="m-0 text-sm font-medium">
                      {t(state.discoversFeishu || provider === 'dingtalk' ? automaticUpdateLabel : '自动同步云文档信息')}
                    </p>
                    <p className="m-0 mt-1 text-xs leading-5 text-muted-foreground">
                      {t(state.discoversFeishu || provider === 'dingtalk'
                        ? '有新内容时自动整理成待确认的更新。'
                        : '每小时检查已选飞书文档的更新，分身学习内容由你确认。')}
                    </p>
                  </div>
                  <Switch
                    checked={autoSyncCloud} onCheckedChange={(next) => void toggleCloudSync(next)}
                    disabled={!!busy || (!autoSyncCloud && !connection?.connected)}
                    aria-label={t(state.discoversFeishu || provider === 'dingtalk' ? automaticUpdateLabel : '自动同步云文档信息')}
                  />
                </div>
              )}
            </div>
          </section>
        </>
      )}
      {error && <p role="alert" className="m-0 rounded-lg bg-red-50 px-3 py-2 text-sm text-red-900">{t(error)}</p>}
      <div className="personal-twin-actions">
        {!draft && addingLinks && !canRead && pendingLinks !== null && (
          <p id="twin-material-selection-hint" role="status" className="m-0 mr-auto text-xs text-muted-foreground">
            {t('添加飞书文档链接或上传文件后继续。')}
          </p>
        )}
        <Button variant="outline" disabled={saving} onClick={onCancel}>{t('取消')}</Button>
        {draft ? (
          <>
            <Button variant="outline" disabled={saving} onClick={() => { setError(''); setDraft(null); }}>
              {t('返回资料')}
            </Button>
            <Button
              className="personal-twin-primary"
              disabled={saving || !validDraft || !name.trim()}
              onClick={confirm}
            >
              {t(saving ? '保存中…' : agent ? '确认同步' : '创建个人分身')}
              {saving ? <LoaderCircle className="animate-spin motion-reduce:animate-none" aria-hidden="true" />
                : <ArrowRight aria-hidden="true" />}
            </Button>
          </>
        ) : (canRead || addingLinks) && (
          <Button
            className="personal-twin-primary"
            disabled={!canRead || !!busy}
            aria-describedby={!canRead
              ? pendingLinks === null ? 'twin-feishu-link-error' : 'twin-material-selection-hint'
              : undefined}
            onClick={() => void readMaterials()}
          >
            {t(busy === 'reading' ? '正在读取资料并整理…' : '读取工作资料')}
            {busy === 'reading' ? <LoaderCircle className="animate-spin motion-reduce:animate-none" aria-hidden="true" />
              : <ArrowRight aria-hidden="true" />}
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
      <fieldset className="personal-twin-profile">
        <legend>{t('工作画像')}</legend>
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
      <div className="grid min-w-0 items-start gap-4 min-[600px]:grid-cols-2">
        <section aria-label="SOP" className="grid min-w-0 gap-2">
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
        <section aria-label={t('技能')} className="grid min-w-0 gap-2">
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
    <details className="personal-twin-artifact">
      <summary className="text-sm font-medium">
        <span className="min-w-0 break-words">{name || t('未命名')}</span>
        <ChevronDown className="personal-twin-artifact-chevron shrink-0 text-muted-foreground transition-transform motion-reduce:transition-none" size={15} aria-hidden="true" />
      </summary>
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
