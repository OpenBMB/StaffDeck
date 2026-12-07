import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Ban,
  Copy,
  Download,
  FileSpreadsheet,
  FileText,
  LoaderCircle,
  RotateCcw,
  Tag,
  Trash2,
} from 'lucide-react';

import AppHeader from '@/components/AppHeader';
import { notify } from '@/components/ui';
import { Button as UIButton } from '@/components/ui/button';
import type { EnterpriseAuthUser } from '@/auth';
import type { AgentCatalogEntry } from '@/lib/agentCatalog';
import { copyTextToClipboard } from '@/lib/clipboard';
import { cn } from '@/lib/utils';
import {
  HEARTS_BUTTON_LABEL,
  IMPORT_CREATED_MESSAGE,
  OTA_REVIEW_MAX_BATCH,
  OTA_REVIEW_MAX_CHARS,
  OTA_REVIEW_MAX_TAGS,
  fetchOtaReviewApiAccess,
  fetchOtaReviewCatalog,
  isAbortError,
  isOtaReviewCatalogNotReady,
  otaReviewErrorMessage,
  runOtaReview,
  runOtaReviewSync,
  syncOtaReviewInline,
  syncOtaReviewJob,
  type OtaReviewImportJobView,
  type OtaReviewInlineAnalysisMeta,
  type ReviewPolarity,
  type ReviewResult,
  type ReviewTag,
} from '@/api/otaReview';
import AgentAppBackButton from './AgentAppBackButton';
import OtaReviewApiDialog from './OtaReviewApiDialog';
import OtaReviewImportDialog from './OtaReviewImportDialog';
import OtaReviewJobDetail from './OtaReviewJobDetail';
import OtaReviewJobList from './OtaReviewJobList';
import {
  splitAndSummarize,
  toRequestItems,
  type ReviewSegment,
} from './otaReviewSplit';

export type OtaReviewWorkspaceProps = {
  entry: AgentCatalogEntry;
  currentUser?: EnterpriseAuthUser;
  onLogout?: () => void;
};

/** 类名常量沿用 `OcrWorkspace` 的取值，保证两个工作台的视觉一致。 */
const FIELD_LABEL_CLASS = 'flex items-center gap-[6px] text-[12px] font-medium leading-none text-[#18181a]';
const HINT_CLASS = 'text-[11px] leading-[1.5] text-[#9a9a9f]';
const CARD_BUTTON_CLASS =
  'flex h-[28px] items-center gap-[4px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[8px] text-[11px] text-[#4a4a4c] transition-colors hover:border-[#ddd9d2] hover:bg-[#f6f7f9] disabled:cursor-not-allowed disabled:opacity-40';

const MODE_HINT = '一个及以上空行分隔一条；一条评价内部的换行不会拆开。';

/** 极性配色：正向绿 / 负向红 / 中性灰（沿用项目语义色，不引新色板）。 */
const POLARITY_META: Record<ReviewPolarity, { label: string; className: string }> = {
  正向: { label: '正向', className: 'bg-[#eaf6ee] text-[#1a7f4b]' },
  负向: { label: '负向', className: 'bg-[#fdecec] text-[#c0392b]' },
  中性: { label: '中性', className: 'bg-[#f2f4f8] text-[#6b7280]' },
};

/** 标签 chip 按**明细自身**的 polarity 上色（已方向过滤，与整条极性必然一致）。 */
const TAG_META: Record<ReviewTag['polarity'], string> = {
  正向: 'border-[#cfe7dc] bg-[#f2faf5] text-[#1a7f4b]',
  负向: 'border-[#f3d0d0] bg-[#fdf3f3] text-[#c0392b]',
};

const PLACEHOLDER_REASON = '占位符文本，未提交模型，直接判中性';

/**
 * 一条的最终展示形态。
 *
 * `origin` 区分「模型返回」「前端本地判定（占位符）」—— 占位符条目不进模型，
 * 但结果里必须有一席之地，否则用户会以为漏了一条。
 */
export type OtaReviewOutcome = {
  id: string;
  text: string;
  polarity: ReviewPolarity | null;
  tags: ReviewTag[];
  reason: string;
  truncated: boolean;
  /** 模型自评置信度偏低——只加一个提示角标，**不改变极性结论**。 */
  lowConfidence: boolean;
  /** 单条失败的原因；有值即红卡。 */
  error: string;
  origin: 'model' | 'local';
};

/** 导出 CSV 的固定列序（P1-1）：`id,text,polarity,tags(分号分隔),reason`。 */
export const CSV_COLUMNS = ['id', 'text', 'polarity', 'tags', 'reason'] as const;

/** 标签在导出里的写法：`维度-分类-明细`，多条用分号。 */
export function formatTag(tag: ReviewTag): string {
  return [tag.dimension, tag.category, tag.detail].filter(Boolean).join('-');
}

/** CSV 单元格转义：含逗号/引号/换行一律加引号，内部引号翻倍（RFC4180）。 */
function csvCell(value: string): string {
  const text = value ?? '';
  if (/[",\n\r]/.test(text)) return `"${text.replace(/"/g, '""')}"`;
  return text;
}

/**
 * 生成 CSV 正文。
 *
 * 固定五列；`tags` 用分号拼接（Excel 默认逗号分隔列，标签里再出现逗号会把列冲散，
 * 所以标签之间刻意不用逗号）。开头补 UTF-8 BOM，Excel 双击打开才不会乱码。
 */
export function buildCsvText(outcomes: OtaReviewOutcome[]): string {
  const header = CSV_COLUMNS.join(',');
  const rows = outcomes.map((outcome) =>
    [
      outcome.id,
      outcome.text,
      outcome.polarity ?? '',
      outcome.tags.map(formatTag).join(';'),
      outcome.error ? `打标失败：${outcome.error}` : outcome.reason,
    ]
      .map(csvCell)
      .join(','),
  );
  return `\ufeff${[header, ...rows].join('\r\n')}\r\n`;
}

/** 复制/下载 JSON 用的正文：只保留稳定字段，不把内部展示态泄漏出去。 */
export function buildJsonText(outcomes: OtaReviewOutcome[]): string {
  return JSON.stringify(
    outcomes.map((outcome) => ({
      id: outcome.id,
      text: outcome.text,
      polarity: outcome.polarity,
      tags: outcome.tags,
      reason: outcome.error ? `打标失败：${outcome.error}` : outcome.reason,
      truncated: outcome.truncated,
      low_confidence: outcome.lowConfidence,
      ...(outcome.error ? { error: outcome.error } : {}),
    })),
    null,
    2,
  );
}

function downloadText(name: string, text: string, mime: string): void {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = name;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

/** 当前时间戳用于导出文件名（`ota-review-20261205-1432.csv`）。 */
function stamp(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`;
}

/**
 * 把「切分结果 + 后端回包」拼成展示列表，顺序严格按输入顺序。
 *
 * 占位符条目在后端根本没有出现在 `results` 里，这里补成中性卡（`origin: 'local'`），
 * 保证「输入几条、结果几条」，用户不会以为漏了一条。
 */
function buildOutcomes(items: ReviewSegment[], results: ReviewResult[]): OtaReviewOutcome[] {
  const byId = new Map(results.map((row) => [row.id, row]));
  return items.map((item) => {
    if (item.placeholder) {
      return {
        id: item.id,
        text: item.text,
        polarity: '中性' as ReviewPolarity,
        tags: [],
        reason: PLACEHOLDER_REASON,
        truncated: false,
        lowConfidence: false,
        error: '',
        origin: 'local' as const,
      };
    }
    const row = byId.get(item.id);
    if (!row) {
      return {
        id: item.id,
        text: item.text,
        polarity: null,
        tags: [],
        reason: '',
        truncated: item.truncated,
        lowConfidence: false,
        error: '服务端没有返回这一条的结果',
        origin: 'model' as const,
      };
    }
    return {
      id: item.id,
      text: item.text || row.text || '',
      polarity: row.error ? null : row.polarity ?? null,
      tags: row.error ? [] : Array.isArray(row.tags) ? row.tags : [],
      reason: row.reason || '',
      truncated: Boolean(row.truncated),
      lowConfidence: Boolean(row.low_confidence),
      error: row.error || '',
      origin: 'model' as const,
    };
  });
}

function countByPolarity(outcomes: OtaReviewOutcome[]): Record<ReviewPolarity, number> {
  const counts: Record<ReviewPolarity, number> = { 正向: 0, 负向: 0, 中性: 0 };
  for (const outcome of outcomes) {
    if (outcome.polarity) counts[outcome.polarity] += 1;
  }
  return counts;
}

/**
 * OTA 渠道评价分析工作台。
 *
 * 左栏粘贴评价（只按空行切分），右栏逐条给出**整条极性**与标签。三条设计取向：
 *
 * 1. **不选模型**：模型由服务端按功能（`feature_key = "ota-review"`）全局配置，页面不提供
 *    模型选择器，请求体也没有 `model_config_id` —— 与 OCR 助手一致。
 * 2. **占位符不烧 token**：`-` / `——` / `无` / `此用户未填写评价内容` 这类条目在前端就判中性、
 *    不进请求体，与服务端口径双保险。
 * 3. **状态一个不漏**：空态 / 加载（可取消）/ 单条失败（可只重试失败项）/ 整批失败（不清空
 *    左侧输入）/ 超长（提交前黄字 + 结果角标）/ 标签库未就绪（黄条 + 按钮禁用）/ 全中性。
 */
export default function OtaReviewWorkspace({ entry, currentUser, onLogout }: OtaReviewWorkspaceProps) {
  const [text, setText] = useState('');

  const [maxBatch, setMaxBatch] = useState(OTA_REVIEW_MAX_BATCH);
  const [maxChars, setMaxChars] = useState(OTA_REVIEW_MAX_CHARS);
  const [catalogVersion, setCatalogVersion] = useState('');
  /** 单条最多标签数（业务硬上限 6，服务端配置只能收紧）。 */
  const [maxTags, setMaxTags] = useState(OTA_REVIEW_MAX_TAGS);
  /** 标签库状态：`ready` 才允许分析；`unavailable` = 后端 409 `CATALOG_NOT_READY`。 */
  const [catalogState, setCatalogState] = useState<'loading' | 'ready' | 'unavailable'>('loading');
  const [catalogError, setCatalogError] = useState('');

  const [running, setRunning] = useState(false);
  const [progressDone, setProgressDone] = useState(0);
  const [progressTotal, setProgressTotal] = useState(0);

  /** 提交时的切分快照：结果永远对着这份，用户之后改文本也不会把表格打乱。 */
  const [snapshot, setSnapshot] = useState<ReviewSegment[]>([]);
  const [outcomes, setOutcomes] = useState<OtaReviewOutcome[] | null>(null);
  const [batchError, setBatchError] = useState('');
  const [warnings, setWarnings] = useState<string[]>([]);
  const [apiOpen, setApiOpen] = useState(false);

  /** v2 增量：tab 编排 + 导入弹窗 + 两条路径共用的同步态。 */
  const [tab, setTab] = useState<'paste' | 'jobs' | 'detail'>('paste');
  const [importOpen, setImportOpen] = useState(false);
  /**
   * 任务列表的外部刷新令牌：建单成功时 +1。
   *
   * 不能只靠 `setTab('jobs')`：导入按钮在顶部栏、任何 tab 都点得到，用户本来就在
   * 「导入任务」tab 时那是一次空操作；而列表的轮询只在「已看到 queued/running 任务」
   * 时才转，刚建出来的任务还不在列表里，于是只能刷新页面才看得到。
   */
  const [jobsRefreshToken, setJobsRefreshToken] = useState(0);
  const [selectedJobId, setSelectedJobId] = useState('');
  /** 有值走 `:sync`（Excel 任务），空值走 `:sync-inline`（粘贴点评）。 */
  const [currentJobId, setCurrentJobId] = useState('');
  const [syncing, setSyncing] = useState(false);
  const [analysisMeta, setAnalysisMeta] = useState<OtaReviewInlineAnalysisMeta>({});

  const abortRef = useRef<AbortController | null>(null);
  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  // 标签库 + 接入信息：前者决定「能不能分析」，后者给出上限与版本。
  useEffect(() => {
    let alive = true;
    fetchOtaReviewCatalog()
      .then((catalog) => {
        if (!alive) return;
        setCatalogState('ready');
        setCatalogVersion(catalog.catalog_version || '');
      })
      .catch((error: unknown) => {
        if (!alive) return;
        if (isOtaReviewCatalogNotReady(error)) {
          setCatalogState('unavailable');
          setCatalogError(otaReviewErrorMessage(error, '标签库尚未就绪'));
          return;
        }
        // 非 409 的失败（例如网络抖动）不阻断分析：真正跑的时候会拿到更准确的错误
        setCatalogState('ready');
      });
    fetchOtaReviewApiAccess()
      .then((access) => {
        if (!alive) return;
        if (Number.isFinite(access.max_batch) && access.max_batch > 0) setMaxBatch(access.max_batch);
        if (Number.isFinite(access.max_chars) && access.max_chars > 0) setMaxChars(access.max_chars);
        if (Number.isFinite(access.max_labels) && access.max_labels! > 0) setMaxTags(access.max_labels!);
        if (access.catalog_version) setCatalogVersion(access.catalog_version);
      })
      .catch(() => {
        // 接入信息拉不到就用常量兜底（与 200 / 1500 一致），不影响使用
      });
    return () => {
      alive = false;
    };
  }, []);

  const summary = useMemo(() => splitAndSummarize(text, maxBatch), [text, maxBatch]);

  const counts = useMemo(() => countByPolarity(outcomes ?? []), [outcomes]);

  const failedItems = useMemo(
    () => (outcomes ?? []).filter((outcome) => Boolean(outcome.error)),
    [outcomes],
  );

  const canRun =
    !running &&
    catalogState !== 'unavailable' &&
    summary.submitCount > 0 &&
    !summary.overBatchLimit;

  /**
   * 真正发请求。
   *
   * @param allItems 本次提交的输入快照（全量，用于把结果按输入顺序摆好）
   * @param targets  本次要请求的条目（整批，或只是上次失败的那些）
   * @param onlyIds  `null` = 整批替换结果；非空 = 只把这几条的新结果盖回旧列表
   *                 （「重试失败项」不能把已经成功的条目冲掉）
   */
  const submit = useCallback(
    async (allItems: ReviewSegment[], targets: ReviewSegment[], onlyIds: Set<string> | null) => {
      if (targets.length === 0) return;
      setRunning(true);
      setBatchError('');
      setWarnings([]);
      setProgressDone(0);
      setProgressTotal(targets.length);
      setSnapshot(allItems);
      // 重新分析粘贴内容后，结果区回到粘贴路径（内联建单），不再指向导入任务。
      setCurrentJobId('');

      const controller = new AbortController();
      abortRef.current = controller;
      // 后端一次性返回整批，没有逐条进度事件：这里的 n 是「还在动」的估计值，
      // 永远走到 N-1 就停，N 只在真正回包后到达（不假装已经完成）。
      const timer = window.setInterval(() => {
        setProgressDone((current) => (current + 1 < targets.length ? current + 1 : current));
      }, 600);

      try {
        const response = await runOtaReview(
          { reviews: toRequestItems(targets), max_tags: maxTags },
          controller.signal,
        );
        if (!aliveRef.current) return;
        setProgressDone(targets.length);
        setWarnings(Array.isArray(response.warnings) ? response.warnings : []);
        if (response.catalog_version) setCatalogVersion(response.catalog_version);
        setAnalysisMeta({
          catalog_version: response.catalog_version || null,
          model_id: response.model?.model_id ?? null,
          model: response.model?.model ?? null,
        });

        const fresh = buildOutcomes(allItems, response.results);
        setOutcomes((previous) => {
          if (!previous || !onlyIds) return fresh;
          const freshById = new Map(fresh.map((outcome) => [outcome.id, outcome]));
          return previous.map((outcome) => (onlyIds.has(outcome.id) ? freshById.get(outcome.id) ?? outcome : outcome));
        });

        const failed = response.results.filter((row) => Boolean(row.error)).length;
        if (failed > 0 || response.ok === false) {
          notify.warning(`分析完成，${failed} 条失败，可点「重试失败项」`);
        } else {
          notify.success(`分析完成：${response.results.length} 条`);
        }
      } catch (error: unknown) {
        if (!aliveRef.current) return;
        if (isAbortError(error)) {
          notify.info('已取消本次分析');
          return;
        }
        if (isOtaReviewCatalogNotReady(error)) setCatalogState('unavailable');
        // 整批失败：右栏给出红 banner 并清空结果，**左侧输入一个字都不动**
        setBatchError(otaReviewErrorMessage(error, '分析失败，请稍后重试'));
        setOutcomes(null);
      } finally {
        window.clearInterval(timer);
        if (aliveRef.current) {
          setRunning(false);
          setProgressTotal(0);
          setProgressDone(0);
        }
        abortRef.current = null;
      }
    },
    // `maxTags` 来自 `:api-access`（服务端可能收紧到 6 以下），必须进依赖，
    // 否则 `useCallback` 会一直用在首帧闭包里，回调到手的是写死的 6。
    [maxTags],
  );

  function start() {
    if (!canRun) return;
    void submit(summary.items, summary.items, null);
  }

  function retryFailed() {
    if (running || snapshot.length === 0 || failedItems.length === 0) return;
    const failedIds = new Set(failedItems.map((outcome) => outcome.id));
    const targets = snapshot.filter((item) => failedIds.has(item.id));
    if (targets.length === 0) return;
    void submit(snapshot, targets, failedIds);
  }

  function cancel() {
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
  }

  function clearAll() {
    setText('');
    setOutcomes(null);
    setSnapshot([]);
    setBatchError('');
    setWarnings([]);
  }

  const csvText = useMemo(() => (outcomes ? buildCsvText(outcomes) : ''), [outcomes]);
  const jsonText = useMemo(() => (outcomes ? buildJsonText(outcomes) : ''), [outcomes]);
  const hasResults = Boolean(outcomes && outcomes.length > 0);
  const syncableCount = useMemo(
    () => (outcomes ?? []).filter((outcome) => !outcome.error && outcome.polarity !== null).length,
    [outcomes],
  );

  /**
   * 结果区两条路径共用的同步 handler。
   *
   * @param jobId      任务详情/列表里点同步时传入；不传则用当前结果区关联的 jobId。
   * @param rowIndices 详情里按行补同步时传入。
   *
   * 有 jobId 走 Excel 任务的 `:sync`，无 jobId 走粘贴点评的 `:sync-inline`；
   * 请求不同，但 toast 三态文案全部由 `runOtaReviewSync` 一份写完。
   */
  const handleSync = useCallback(
    async (jobId?: string, rowIndices?: number[]) => {
      if (syncing) return;
      const targetJobId = jobId || currentJobId;
      if (!targetJobId && syncableCount === 0) return;
      setSyncing(true);
      try {
        await runOtaReviewSync(
          () => {
            if (targetJobId) {
              return syncOtaReviewJob({ job_id: targetJobId, row_indices: rowIndices ?? null });
            }
            const results: ReviewResult[] = (outcomes ?? [])
              .filter((outcome) => !outcome.error && outcome.polarity !== null)
              .slice(0, maxBatch)
              .map((outcome) => ({
                id: outcome.id,
                text: outcome.text,
                polarity: outcome.polarity,
                tags: outcome.tags,
                reason: outcome.reason,
                truncated: outcome.truncated,
                low_confidence: outcome.lowConfidence,
              }));
            return syncOtaReviewInline({ results, analysis_meta: analysisMeta });
          },
          {
            success: (message: string) => notify.success(message),
            error: (message: string) => notify.error(message),
          },
        );
      } finally {
        if (aliveRef.current) setSyncing(false);
      }
    },
    [aliveRef, syncing, currentJobId, syncableCount, outcomes, maxBatch, analysisMeta],
  );

  function handleImported(job: OtaReviewImportJobView) {
    setCurrentJobId(job.id);
    setSelectedJobId(job.id);
    setImportOpen(false);
    setTab('jobs');
    // 让已经挂载的任务列表立刻重拉一次：新任务此时只存在于后端，列表里没有它，
    // 而轮询只在「列表已含活动任务」时才转，不推这一把就只能刷新页面。
    setJobsRefreshToken((token) => token + 1);
    notify.success(IMPORT_CREATED_MESSAGE);
  }

  async function copyJson() {
    try {
      await copyTextToClipboard(jsonText);
      notify.success('已复制 JSON');
    } catch {
      notify.error('复制失败，请手动选中');
    }
  }

  async function copyCsv() {
    try {
      await copyTextToClipboard(csvText);
      notify.success('已复制 CSV');
    } catch {
      notify.error('复制失败，请手动选中');
    }
  }

  const skeletonCount = Math.min(Math.max(progressTotal, 1), 6);
  const allNeutral = hasResults && outcomes!.every((outcome) => !outcome.error && outcome.polarity === '中性');

  return (
    <div className="min-h-full box-border px-[48px] pt-[20px] pb-[43px] max-[900px]:px-[16px]">
      <AppHeader
        className="mb-[16px]"
        onLogout={onLogout}
        userName={currentUser?.username}
        title={`Agent 广场 · ${entry.name}`}
      />

      <div className="flex h-[calc(100vh-190px)] min-h-[560px] flex-col gap-[14px] rounded-[20px] bg-white p-[16px] shadow-[0_-4px_16px_0_rgba(0,0,0,0.05)]">
        <div className="flex flex-wrap items-center justify-between gap-[12px]">
          <div className="flex items-center gap-[6px]">
            <button
              type="button"
              onClick={() => setTab('paste')}
              className={`h-[26px] rounded-[8px] px-[10px] text-[12px] transition-colors ${
                tab === 'paste'
                  ? 'bg-[#18181a] text-white'
                  : 'border-[0.5px] border-[#e6e4df] text-[#4a4a4c] hover:bg-[#f6f7f9]'
              }`}
            >
              粘贴点评
            </button>
            <button
              type="button"
              onClick={() => { setSelectedJobId(''); setTab('jobs'); }}
              className={`h-[26px] rounded-[8px] px-[10px] text-[12px] transition-colors ${
                tab === 'jobs' || tab === 'detail'
                  ? 'bg-[#18181a] text-white'
                  : 'border-[0.5px] border-[#e6e4df] text-[#4a4a4c] hover:bg-[#f6f7f9]'
              }`}
            >
              导入任务
            </button>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-[12px]">
            <button
              type="button"
              onClick={() => setImportOpen(true)}
              className="flex h-[26px] items-center gap-[5px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[10px] text-[12px] text-[#4a4a4c] transition-colors hover:border-[#ddd9d2] hover:bg-[#f6f7f9] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#18181a]"
            >
              <FileSpreadsheet className="size-[12px]" />
              导入 Excel
            </button>
            <button
              type="button"
              onClick={() => setApiOpen(true)}
              className="flex h-[26px] items-center gap-[5px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[10px] text-[12px] text-[#4a4a4c] transition-colors hover:border-[#ddd9d2] hover:bg-[#f6f7f9] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#18181a]"
            >
              <Tag className="size-[12px]" />
              API 接入
            </button>
            <AgentAppBackButton />
          </div>
        </div>

        {catalogState === 'unavailable' && (
          <div
            role="alert"
            className="flex items-start gap-[8px] rounded-[8px] border-[0.5px] border-[#f0d9a8] bg-[#fffaeb] px-[10px] py-[8px] text-[11px] leading-[1.6] text-[#b45309]"
          >
            <AlertTriangle className="mt-[1px] size-[13px] shrink-0" />
            <span>
              标签库未加载（版本缺失或校验失败），当前不可分析。
              {catalogError ? `（${catalogError}）` : ''}
              请联系平台维护者执行标签库转换脚本后重试。
            </span>
          </div>
        )}

        {tab === 'paste' && (
        <div className="flex min-h-0 flex-1 gap-[18px] max-[900px]:flex-col">
          {/* ---------------- 左栏：输入 ---------------- */}
          <div className="flex w-[42%] min-w-0 shrink-0 flex-col border-r-[0.5px] border-[#eef0f5] pr-[16px] max-[900px]:w-full max-[900px]:border-r-0 max-[900px]:border-b-[0.5px] max-[900px]:pb-[16px]">
            <div className="flex min-h-0 flex-1 flex-col gap-[10px]">
              <div className="flex flex-col gap-[6px]">
                <div className="flex items-baseline justify-between gap-[8px]">
                  <div className={FIELD_LABEL_CLASS}>评价内容</div>
                  <div className={HINT_CLASS}>{MODE_HINT}</div>
                </div>

                <textarea
                  value={text}
                  aria-label="粘贴评价内容"
                  placeholder={'粘贴评价内容\n\n按空行分隔多条；单行也算一条。'}
                  onChange={(event) => setText(event.target.value)}
                  className="min-h-[150px] w-full flex-1 resize-none rounded-[10px] border-[0.5px] border-[#e6e4df] bg-white px-[10px] py-[8px] text-[12px] leading-[1.7] text-[#18181a] outline-none transition-colors placeholder:text-[#9a9a9f] focus:border-[#18181a]"
                />
              </div>

              <div className="flex flex-wrap items-center gap-[8px] text-[11px] text-[#6d6d72]">
                <span>
                  已识别 {summary.count} 条 · 共 {summary.totalChars} 字
                </span>
                {summary.placeholderCount > 0 && (
                  <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">
                    {summary.placeholderCount} 条占位符直接判中性
                  </span>
                )}
                {summary.overBatchLimit && (
                  <span className="text-[11px] text-[#b45309]">
                    超过 {maxBatch} 条上限，请分批提交
                  </span>
                )}
              </div>

              {summary.items.length > 0 && (
                <div className="flex min-h-0 flex-1 flex-col gap-[4px] overflow-y-auto pr-[2px]">
                  {summary.items.slice(0, 50).map((item) => (
                    <div key={item.id} className="flex items-start gap-[6px] text-[11px] leading-[1.5]">
                      <span className="w-[26px] shrink-0 text-[#9a9a9f]">#{item.index + 1}</span>
                      <span className="min-w-0 flex-1 truncate text-[#4a4a4c]" title={item.text}>
                        {item.text}
                      </span>
                      <span className="shrink-0 text-[10px] text-[#9a9a9f]">{item.chars} 字</span>
                      {item.placeholder && (
                        <span className="shrink-0 rounded-[4px] bg-[#f2f4f8] px-[4px] text-[10px] text-[#6b7280]">
                          占位符
                        </span>
                      )}
                      {item.truncated && (
                        <span className="shrink-0 text-[10px] text-[#b45309]">
                          已截断至 {maxChars} 字
                        </span>
                      )}
                    </div>
                  ))}
                  {summary.items.length > 50 && (
                    <span className={HINT_CLASS}>仅展示前 50 条，其余照样会提交</span>
                  )}
                </div>
              )}

              {summary.truncatedIndexes.length > 0 && (
                <div className="rounded-[8px] bg-[#fffaeb] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#b45309]">
                  第 {summary.truncatedIndexes.map((index) => index + 1).join('、')} 条超过 {maxChars}{' '}
                  字，超出部分不参与分析（结果会标「已截断」）。
                </div>
              )}
            </div>

            <div className="flex shrink-0 flex-col gap-[8px] border-t-[0.5px] border-[#eef0f5] pt-[12px]">
              <span className={HINT_CLASS}>
                单条上限 {maxChars} 字、单批上限 {maxBatch} 条；极性只看原文褒贬事实，标签最多{' '}
                {maxTags} 个。
              </span>
              <div className="grid grid-cols-[86px_minmax(0,1fr)] gap-[8px]">
                <UIButton
                  variant="outline"
                  onClick={clearAll}
                  disabled={running || (!text && !hasResults)}
                  className="h-[38px] w-full justify-center gap-[6px] rounded-[10px] text-[13px] font-normal"
                >
                  <Trash2 className="size-[13px]" />
                  清空
                </UIButton>
                {running ? (
                  <UIButton
                    variant="outline"
                    onClick={cancel}
                    className="h-[38px] w-full justify-center gap-[6px] rounded-[10px] border-[#f3d0d0] text-[13px] font-normal text-[#c0392b] hover:bg-[#fdf7f7]"
                  >
                    <Ban className="size-[13px]" />
                    取消
                  </UIButton>
                ) : (
                  <UIButton
                    onClick={start}
                    disabled={!canRun}
                    className="h-[38px] w-full justify-center gap-[6px] rounded-[10px] bg-[#18181a] px-[12px] text-[13px] font-normal text-white hover:bg-[#303030] disabled:cursor-not-allowed disabled:bg-[#c9cfda]"
                  >
                    <FileText className="size-[13px]" />
                    开始分析
                  </UIButton>
                )}
              </div>
            </div>
          </div>

          {/* ---------------- 右栏：结果 ---------------- */}
          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            {batchError && (
              <div
                role="alert"
                className="mb-[10px] flex flex-wrap items-center gap-[8px] rounded-[10px] border-[0.5px] border-[#f3d0d0] bg-[#fdf7f7] px-[12px] py-[8px] text-[12px] leading-[1.6] text-[#c0392b]"
              >
                <AlertTriangle className="size-[14px] shrink-0" />
                <span className="min-w-0 flex-1">分析失败：{batchError}</span>
                <UIButton
                  variant="outline"
                  onClick={start}
                  disabled={!canRun}
                  className="h-[26px] rounded-[8px] px-[10px] text-[11px]"
                >
                  重试
                </UIButton>
              </div>
            )}

            {warnings.length > 0 && (
              <div className="mb-[10px] flex flex-col gap-[2px] rounded-[8px] bg-[#fffaeb] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#b45309]">
                {warnings.map((warning, index) => (
                  <span key={index}>{warning}</span>
                ))}
              </div>
            )}

            {!hasResults && !running && !batchError && (
              <div className="grid min-h-[320px] flex-1 place-items-center content-center gap-[8px] rounded-[12px] border-[0.5px] border-dashed border-[#e6e4df] px-[24px] py-[40px] text-center">
                <Tag className="size-[20px] text-[#c2c8d4]" />
                <span className="text-[14px] font-medium text-[#18181a]">粘贴评价后点开始分析</span>
                <span className="max-w-[420px] text-[12px] leading-[1.7] text-[#6d6d72]">
                  每条给出一个整条结论（正向 / 负向 / 中性）与最多 {maxTags}{' '}
                  个标签。含任何吐槽即为负向（混合评价也算）；标签库没覆盖的方面照常判极性、标签留空。
                </span>
                <div className="mt-[6px] flex flex-wrap items-center justify-center gap-[6px]">
                  {(['正向', '负向', '中性'] as ReviewPolarity[]).map((polarity) => (
                    <span
                      key={polarity}
                      className={cn('rounded-[4px] px-[6px] py-[1px] text-[10px]', POLARITY_META[polarity].className)}
                    >
                      {POLARITY_META[polarity].label}
                    </span>
                  ))}
                </div>
              </div>
            )}

            {running && (
              <div className="flex min-h-0 flex-1 flex-col gap-[8px]">
                <div className="flex items-center gap-[6px] rounded-[10px] border-[0.5px] border-[#eef0f5] px-[12px] py-[8px]">
                  <LoaderCircle className="size-[14px] animate-spin text-[#6d6d72]" />
                  <span className="text-[12px] text-[#4a4a4c]">
                    分析中 {progressDone}/{progressTotal}
                  </span>
                  <span className={HINT_CLASS}>关闭思考模式逐条打标，条数多时会久一些</span>
                </div>
                <div className="flex min-h-0 flex-1 flex-col gap-[8px] overflow-y-auto pr-[2px]">
                  {Array.from({ length: skeletonCount }).map((_, index) => (
                    <div
                      key={index}
                      data-testid="ota-skeleton"
                      className="animate-pulse rounded-[12px] border-[0.5px] border-[#eef0f5] px-[12px] py-[10px]"
                    >
                      <div className="h-[10px] w-[60px] rounded bg-[#eef0f5]" />
                      <div className="mt-[8px] h-[10px] w-[70%] rounded bg-[#f2f4f8]" />
                      <div className="mt-[6px] h-[10px] w-[45%] rounded bg-[#f2f4f8]" />
                    </div>
                  ))}
                </div>
              </div>
            )}

            {!running && outcomes && outcomes.length > 0 && (
              <>
                <div className="flex flex-wrap items-center gap-[8px] border-b-[0.5px] border-[#eef0f5] pb-[10px]">
                  <div className="flex min-w-0 flex-wrap items-center gap-[6px] text-[11px] text-[#6d6d72]">
                    <span className="text-[13px] font-medium text-[#18181a]">{outcomes.length} 条</span>
                    <span>负向 {counts.负向}</span>
                    <span>·</span>
                    <span>正向 {counts.正向}</span>
                    <span>·</span>
                    <span>中性 {counts.中性}</span>
                    {catalogVersion && (
                      <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">
                        标签库 v{catalogVersion}
                      </span>
                    )}
                  </div>
                  <div className="ml-auto flex flex-wrap items-center gap-[6px]">
                    {syncableCount > 0 && (
                      <button
                        type="button"
                        onClick={() => void handleSync()}
                        disabled={syncing}
                        data-testid="ota-hearts-sync"
                        className={CARD_BUTTON_CLASS}
                      >
                        {syncing ? <LoaderCircle className="size-[12px] animate-spin" /> : null}
                        {syncing ? '同步中…' : HEARTS_BUTTON_LABEL}
                      </button>
                    )}
                    {failedItems.length > 0 && (
                      <button type="button" onClick={retryFailed} className={CARD_BUTTON_CLASS}>
                        <RotateCcw className="size-[12px]" />
                        重试失败项（{failedItems.length}）
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => void copyJson()}
                      className={CARD_BUTTON_CLASS}
                    >
                      <Copy className="size-[12px]" />
                      复制 JSON
                    </button>
                    <button
                      type="button"
                      onClick={() => void copyCsv()}
                      className={CARD_BUTTON_CLASS}
                    >
                      <Copy className="size-[12px]" />
                      复制 CSV
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        downloadText(`ota-review-${stamp()}.csv`, csvText, 'text/csv;charset=utf-8')
                      }
                      className={CARD_BUTTON_CLASS}
                    >
                      <Download className="size-[12px]" />
                      下载 CSV
                    </button>
                  </div>
                </div>

                {allNeutral && (
                  <div className="mt-[8px] rounded-[8px] bg-[#f6f7f9] px-[10px] py-[6px] text-[11px] leading-[1.6] text-[#6b7280]">
                    本批全部判为中性：既无夸赞也无吐槽，只有客观陈述或提问。
                  </div>
                )}

                <div className="mt-[10px] min-h-0 flex-1 space-y-[8px] overflow-y-auto pr-[2px]">
                  {outcomes.map((outcome) => (
                    <ResultCard key={outcome.id} outcome={outcome} />
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
        )}

        {tab === 'jobs' && (
          <OtaReviewJobList
            active={tab === 'jobs'}
            refreshToken={jobsRefreshToken}
            onOpenJob={(jobId) => { setSelectedJobId(jobId); setTab('detail'); }}
            onSync={(jobId) => { void handleSync(jobId); }}
          />
        )}
        {tab === 'detail' && selectedJobId && (
          <OtaReviewJobDetail
            jobId={selectedJobId}
            active={tab === 'detail'}
            onBack={() => setTab('jobs')}
            onSync={(jobId, rowIndices) => { void handleSync(jobId, rowIndices); }}
          />
        )}
      </div>

      <OtaReviewImportDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        onImported={handleImported}
      />
      <OtaReviewApiDialog open={apiOpen} onClose={() => setApiOpen(false)} />
    </div>
  );
}

/** 单条结果卡：极性徽标 + 标签 chip + 理由；失败变红卡，超长带角标。 */
function ResultCard({ outcome }: { outcome: OtaReviewOutcome }) {
  const meta = outcome.polarity ? POLARITY_META[outcome.polarity] : null;

  return (
    <section
      data-testid="ota-result-card"
      className={cn(
        'rounded-[12px] border-[0.5px] px-[12px] py-[10px]',
        outcome.error ? 'border-[#f3d0d0] bg-[#fdf7f7]' : 'border-[#eef0f5] bg-white',
      )}
    >
      <div className="flex flex-wrap items-center gap-[6px]">
        <span className="text-[12px] font-medium text-[#18181a]">#{outcome.id.replace(/^r/, '')}</span>
        {meta ? (
          <span className={cn('rounded-[4px] px-[6px] py-[1px] text-[10px] font-medium', meta.className)}>
            {meta.label}
          </span>
        ) : (
          <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">失败</span>
        )}
        {outcome.error ? (
          <span className="text-[10px] text-[#c0392b]">打标失败</span>
        ) : outcome.tags.length > 0 ? (
          <span className="text-[11px] text-[#6d6d72]">{outcome.tags.length} 个标签</span>
        ) : (
          <span className="text-[11px] text-[#9a9a9f]">
            {outcome.polarity === '中性' ? '无标签（中性）' : '无标签（标签库未覆盖该方面）'}
          </span>
        )}
        {outcome.truncated && (
          <span
            title="原文超过单条上限，超出部分未参与分析"
            className="rounded-[4px] bg-[#fffaeb] px-[6px] py-[1px] text-[10px] text-[#b45309]"
          >
            已截断
          </span>
        )}
        {outcome.lowConfidence && (
          <span
            title="模型对这条的判定置信度偏低，建议人工复核"
            className="rounded-[4px] bg-[#fffaeb] px-[6px] py-[1px] text-[10px] text-[#b45309]"
          >
            置信度偏低
          </span>
        )}
        {outcome.origin === 'local' && (
          <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">
            未提交模型
          </span>
        )}
      </div>

      <div className="mt-[6px] line-clamp-2 text-[11px] leading-[1.6] text-[#4a4a4c]" title={outcome.text}>
        {outcome.text}
      </div>

      {outcome.tags.length > 0 && (
        <div className="mt-[6px] flex flex-wrap gap-[4px]">
          {outcome.tags.map((tag, index) => (
            <span
              key={`${tag.detail}-${index}`}
              title={[tag.dimension, tag.category].filter(Boolean).join('-')}
              className={cn(
                'rounded-[4px] border-[0.5px] px-[6px] py-[1px] text-[10px]',
                // 后端若给出预期外的极性值，退回中性灰而不是误染成正向绿
                TAG_META[tag.polarity] || 'border-[#e6e8ee] bg-[#f2f4f8] text-[#6b7280]',
              )}
            >
              {formatTag(tag)}
            </span>
          ))}
        </div>
      )}

      {outcome.error ? (
        <div className="mt-[6px] text-[11px] leading-[1.6] text-[#c0392b]">打标失败：{outcome.error}</div>
      ) : (
        outcome.reason && (
          <div className="mt-[6px] text-[11px] leading-[1.6] text-[#9a9a9f]">理由：{outcome.reason}</div>
        )
      )}
    </section>
  );
}