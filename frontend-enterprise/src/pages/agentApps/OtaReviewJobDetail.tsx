import { useCallback, useMemo, useState } from 'react';
import { ChevronLeft, ChevronRight, LoaderCircle } from 'lucide-react';

import {
  HEARTS_BUTTON_LABEL,
  OTA_JOB_DETAIL_POLL_MS,
  fetchOtaReviewJob,
  isOtaJobActive,
  otaReviewErrorMessage,
  retryOtaReviewJob,
  type OtaReviewImportJobView,
  type OtaReviewImportRowView,
} from '@/api/otaReview';
import { notify } from '@/components/ui';

import { useOtaJobPolling } from './OtaReviewJobList';
import { formatTag, tagChipClass } from './otaTagDisplay';

export type OtaReviewJobDetailProps = {
  jobId: string;
  active?: boolean;
  onBack: () => void;
  /** 与结果区共用的 handler：可指定行号补同步。 */
  onSync: (jobId: string, rowIndices?: number[]) => void;
};

const SMALL_BUTTON =
  'flex h-[26px] items-center gap-[4px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[8px] text-[11px] text-[#4a4a4c] transition-colors hover:bg-[#f6f7f9] disabled:cursor-not-allowed disabled:opacity-40';

const ROW_LIMIT = 50;

/** 从 `analysis_json` 里取展示字段；结构缺字段时给空值而不是崩页面。 */
function analysisValue(row: OtaReviewImportRowView, key: string): string {
  const value = row.analysis_json?.[key];
  return typeof value === 'string' ? value : '';
}

/**
 * 行内标签的展示形态。
 *
 * 刻意**不用** `ReviewTag` 做返回类型：详情页的标签来自
 * `analysis_json: Record<string, unknown>`（后端落库的 JSON 列），运行时可能是脏数据，
 * 而 `ReviewTag` 的三级字段与 `polarity` 都是必填的强类型。用宽类型接住脏值、再让
 * `tagChipClass` 对未知极性兜底成灰色，比在这里 `as` 硬转安全。
 */
type ImportRowTag = {
  dimension: string;
  category: string;
  detail: string;
  /** 可能是 `'正向' | '负向'`，也可能是脏值；配色由 `tagChipClass` 决定。 */
  polarity: string;
};

/** 只接受字符串，其它（number / null / 对象）一律当缺省。 */
function textField(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

/**
 * 从 `analysis_json.tags` 里取出可展示的标签；结构不合法一律当空数组，绝不抛错。
 *
 * 守卫口径：`tags` 必须是数组、每个元素必须是对象、三级字段里至少要有一个非空字符串
 * （全空的对象渲染出来是空 chip，等于没显示，不如按「无标签」处理成 `—`）。
 */
function analysisTags(row: OtaReviewImportRowView): ImportRowTag[] {
  const raw = row.analysis_json?.tags;
  if (!Array.isArray(raw)) return [];
  const tags: ImportRowTag[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    const record = item as Record<string, unknown>;
    const tag: ImportRowTag = {
      dimension: textField(record.dimension),
      category: textField(record.category),
      detail: textField(record.detail),
      polarity: textField(record.polarity),
    };
    if (!tag.dimension && !tag.category && !tag.detail) continue;
    tags.push(tag);
  }
  return tags;
}

/**
 * 同步状态的展示标记：用 ✅ / ❌ 代替英文枚举（`none`/`synced`/...）与「是/否」文案。
 *
 * - `none`（未同步）也用 ❌，但配灰色 `tone` —— 它表示「还没同步」，不是「同步失败」，
 *   两者靠 `title` 区分（用户要求 ✅/❌ 表示是否，所以差异不能只体现在颜色上）。
 * - `syncing` 保留 ⏳ 是刻意的：它是真实存在的进行中状态，标成 ❌ 等于撒谎；且它是一过
 *   性状态，用户基本看不到。
 * - ❌ 不用 emoji 变体（`❌️` / `✖️`），避免不同平台渲染成彩色方块。
 */
const SYNC_MARK: Record<string, { mark: string; label: string; tone: string }> = {
  synced: { mark: '✅', label: '已同步', tone: 'text-[#2f7a4d]' },
  syncing: { mark: '⏳', label: '同步中', tone: 'text-[#b45309]' },
  failed: { mark: '❌', label: '同步失败', tone: 'text-[#c0392b]' },
  none: { mark: '❌', label: '未同步', tone: 'text-[#9a9a9f]' },
};

/** 未知/缺省的同步状态一律按「未同步」展示，不把原始枚举漏到页面上。 */
function syncMark(status?: string | null) {
  return SYNC_MARK[status ?? 'none'] ?? SYNC_MARK.none;
}

/**
 * 任务详情：摘要 + 行明细（分页 / 只看失败）+ 失败行重试 + 同步入口。
 *
 * 明细渲染 `content`（点评内容）、结果极性、**匹配出的标签**与同步状态：原表字段留在
 * `source_fields_json` 里，不铺到页面上（用户明确要求）。
 *
 * 标签列的配色/文案口径来自 `otaTagDisplay`（与工作台结果卡共用同一套色板），
 * 不要在调用处另写色值。
 */
export default function OtaReviewJobDetail({
  jobId,
  active = true,
  onBack,
  onSync,
}: OtaReviewJobDetailProps) {
  const [job, setJob] = useState<OtaReviewImportJobView | null>(null);
  const [rows, setRows] = useState<OtaReviewImportRowView[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [onlyFailed, setOnlyFailed] = useState(false);
  const [error, setError] = useState('');
  const [retrying, setRetrying] = useState(false);

  const load = useCallback(async () => {
    try {
      const payload = await fetchOtaReviewJob(jobId, {
        row_offset: offset,
        row_limit: ROW_LIMIT,
        ...(onlyFailed ? { analysis_status: 'failed' } : {}),
      });
      setJob(payload.job ?? null);
      setRows(Array.isArray(payload.rows) ? payload.rows : []);
      setTotal(payload.total ?? 0);
      setError('');
      return isOtaJobActive(payload.job?.status);
    } catch (caught: unknown) {
      setError(otaReviewErrorMessage(caught, '任务详情加载失败'));
      return false;
    }
  }, [jobId, offset, onlyFailed]);

  const refresh = useOtaJobPolling({ enabled: active, intervalMs: OTA_JOB_DETAIL_POLL_MS, load });

  const failedCount = useMemo(
    () => rows.filter((row) => row.analysis_status === 'failed').length,
    [rows],
  );

  async function retryFailed() {
    setRetrying(true);
    try {
      await retryOtaReviewJob(jobId, true);
      notify.success('已重新入队，正在重试失败行');
      refresh();
    } catch (caught: unknown) {
      notify.error(otaReviewErrorMessage(caught, '重试失败'));
    } finally {
      setRetrying(false);
    }
  }

  const percent = Math.round((job?.progress ?? 0) * 100);
  const jobSyncMark = syncMark(job?.sync_status);

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-[10px]">
      <div className="flex flex-wrap items-center gap-[8px] border-b-[0.5px] border-[#eef0f5] pb-[10px]">
        <button type="button" onClick={onBack} className={SMALL_BUTTON}>
          <ChevronLeft className="size-[12px]" />
          返回任务列表
        </button>
        <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-[#18181a]">
          任务详情：{job?.filename ?? jobId}
        </span>
        {job && (
          <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">
            {job.status}
          </span>
        )}
      </div>

      {error && (
        <div role="alert" className="rounded-[8px] bg-[#fdf7f7] px-[10px] py-[6px] text-[11px] text-[#c0392b]">
          {error}
        </div>
      )}

      {job && (
        <div className="flex flex-col gap-[6px] rounded-[10px] border-[0.5px] border-[#eef0f5] px-[12px] py-[10px]">
          <div className="flex flex-wrap items-center gap-[8px] text-[11px] text-[#6d6d72]">
            <span>阶段：{job.stage}</span>
            <span>进度 {job.succeeded_rows ?? 0}/{job.total_rows ?? 0}</span>
            <span>{percent}%</span>
            {isOtaJobActive(job.status) && <LoaderCircle className="size-[11px] animate-spin" />}
            {job.error && <span className="text-[#c0392b]">{job.error}</span>}
          </div>
          <div className="flex flex-wrap gap-[12px] text-[11px] text-[#4a4a4c]">
            <span>识别格式：{String(job.metadata_json?.profile_name ?? '—')}</span>
            <span>已同步：{job.synced_rows ?? 0}</span>
            <span className="flex items-center gap-[4px]">
              同步状态：
              <span data-testid="ota-job-sync-mark" className={jobSyncMark.tone} title={jobSyncMark.label}>
                {jobSyncMark.mark}
              </span>
            </span>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-[6px]">
        <button
          type="button"
          onClick={() => { setOffset(0); setOnlyFailed(false); refresh(); }}
          className={SMALL_BUTTON}
        >
          所有行
        </button>
        <button
          type="button"
          onClick={() => { setOffset(0); setOnlyFailed(true); refresh(); }}
          className={SMALL_BUTTON}
        >
          只看失败
        </button>
        <span className="text-[11px] text-[#9a9a9f]">共 {total} 行</span>
        <span className="ml-auto flex items-center gap-[6px]">
          <button
            type="button"
            onClick={() => setOffset((value) => Math.max(0, value - ROW_LIMIT))}
            disabled={offset === 0}
            className={SMALL_BUTTON}
          >
            <ChevronLeft className="size-[12px]" />
            上一页
          </button>
          <button
            type="button"
            onClick={() => setOffset((value) => value + ROW_LIMIT)}
            disabled={offset + ROW_LIMIT >= total}
            className={SMALL_BUTTON}
          >
            下一页
            <ChevronRight className="size-[12px]" />
          </button>
        </span>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto rounded-[10px] border-[0.5px] border-[#eef0f5]">
        <table className="w-full border-collapse text-left text-[11px]">
          <thead className="sticky top-0 bg-[#f6f7f9] text-[#6d6d72]">
            <tr>
              <th className="w-[52px] px-[8px] py-[6px] font-medium">行号</th>
              <th className="px-[8px] py-[6px] font-medium">点评内容</th>
              <th className="w-[80px] px-[8px] py-[6px] font-medium">结果</th>
              {/* 标签列不设固定宽度：吃掉剩余空间，长标签靠 flex-wrap 换行而不是把表格撑宽 */}
              <th className="px-[8px] py-[6px] font-medium">标签</th>
              <th className="w-[100px] px-[8px] py-[6px] font-medium">同步状态</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const rowSyncMark = syncMark(row.sync_status);
              const rowTags = analysisTags(row);
              return (
                <tr key={row.row_index} data-testid="ota-import-job-row" className="border-t-[0.5px] border-[#eef0f5]">
                  <td className="px-[8px] py-[6px] align-top text-[#9a9a9f]">{row.row_index}</td>
                  <td className="max-w-[320px] px-[8px] py-[6px] align-top text-[#4a4a4c]">
                    <span className="line-clamp-2" title={row.content}>{row.content}</span>
                    {row.analysis_status === 'failed' && (
                      <span className="ml-[6px] text-[#c0392b]">{analysisValue(row, 'error') || '解析失败'}</span>
                    )}
                  </td>
                  <td className="px-[8px] py-[6px] align-top text-[#4a4a4c]">
                    {/* 极性只有三个字；判定理由挂在 title 上，不新增可见行 */}
                    <span title={analysisValue(row, 'reason')}>
                      {analysisValue(row, 'polarity') || row.analysis_status}
                    </span>
                  </td>
                  <td className="px-[8px] py-[6px] align-top text-[#4a4a4c]" data-testid="ota-import-row-tags">
                    {rowTags.length > 0 ? (
                      <div className="flex flex-wrap gap-[4px]">
                        {rowTags.map((tag, index) => {
                          const text = formatTag(tag);
                          return (
                            <span
                              key={`${text}-${index}`}
                              data-testid="ota-import-row-tag"
                              title={`${text}（${tag.polarity || '极性未知'}）`}
                              className={`rounded-[4px] border-[0.5px] px-[5px] py-[1px] text-[10px] leading-[1.5] ${tagChipClass(tag.polarity)}`}
                            >
                              {text}
                            </span>
                          );
                        })}
                      </div>
                    ) : (
                      // 无标签（中性 / 解析失败 / 未打标）不留白，避免看起来像渲染失败
                      <span className="text-[#9a9a9f]">—</span>
                    )}
                  </td>
                  <td className="px-[8px] py-[6px] align-top text-[#6d6d72]">
                    <span data-testid="ota-import-row-sync-mark" className={rowSyncMark.tone} title={rowSyncMark.label}>
                      {rowSyncMark.mark}
                    </span>
                    {row.sync_status === 'failed' && (
                      <button
                        type="button"
                        onClick={() => onSync(jobId, [row.row_index])}
                        className="ml-[4px] text-[#c0392b] underline"
                      >
                        补同步
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {rows.length === 0 && (
          <div className="grid min-h-[120px] place-items-center text-[11px] text-[#9a9a9f]">暂无明细</div>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-[8px] border-t-[0.5px] border-[#eef0f5] pt-[10px]">
        <button
          type="button"
          onClick={() => void retryFailed()}
          disabled={retrying || failedCount === 0 || isOtaJobActive(job?.status)}
          className={SMALL_BUTTON}
        >
          重试失败行{failedCount > 0 ? `（${failedCount}）` : ''}
        </button>
        <button
          type="button"
          onClick={() => onSync(jobId)}
          disabled={isOtaJobActive(job?.status)}
          className="flex h-[28px] items-center rounded-[8px] bg-[#18181a] px-[10px] text-[11px] text-white hover:bg-[#303030] disabled:cursor-not-allowed disabled:opacity-40"
        >
          {HEARTS_BUTTON_LABEL}
        </button>
        <button type="button" onClick={refresh} className={SMALL_BUTTON}>
          刷新
        </button>
      </div>
    </div>
  );
}
