import { useCallback, useEffect, useRef, useState } from 'react';
import { LoaderCircle, RefreshCw } from 'lucide-react';

import {
  HEARTS_BUTTON_LABEL,
  OTA_JOB_LIST_POLL_MS,
  fetchOtaReviewJobs,
  isOtaJobActive,
  otaReviewErrorMessage,
  retryOtaReviewJob,
  type OtaReviewImportJobView,
  type OtaReviewTokenTotals,
} from '@/api/otaReview';
import { notify } from '@/components/ui';

import { formatElapsedMs, formatTokenAmount } from './otaReviewMetrics';

export type OtaReviewJobListProps = {
  /** 只有 tab 处于激活态才轮询；切走后组件卸载，请求一并停止。 */
  active?: boolean;
  /**
   * 外部强制刷新令牌：工作台建单成功时 +1。
   *
   * 少了它就会出现「导入成功后要手动刷新页面才看到任务」——因为建单是在弹窗里
   * 完成的，列表这边既没有新任务可轮询（`activeRef` 为 false 就不转了），
   * `setTab('jobs')` 在已经停在任务 tab 时又是个空操作，already-mounted 的列表
   * 不会自己重拉。
   */
  refreshToken?: number;
  onOpenJob: (jobId: string) => void;
  /** 与结果区共用同一个 workspace handler。 */
  onSync: (jobId: string) => void;
};

const STATUS_FILTERS = [
  { value: '', label: '全部' },
  { value: 'queued', label: 'queued' },
  { value: 'running', label: 'running' },
  { value: 'succeeded', label: 'succeeded' },
  { value: 'failed', label: 'failed' },
] as const;

/** 列表分页：每页 10 个任务（需求口径）。 */
const PAGE_SIZE = 10;

const SMALL_BUTTON =
  'flex h-[26px] items-center gap-[4px] rounded-[8px] border-[0.5px] border-[#e6e4df] px-[8px] text-[11px] text-[#4a4a4c] transition-colors hover:bg-[#f6f7f9] disabled:cursor-not-allowed disabled:opacity-40';

/**
 * 通用轮询：列表 5s / 详情 2s，规则见 ARCH-v2 §3.9。
 *
 * - `load()` 返回是否仍处于活动态（queued/running）；活动态停止后再补拉一次才真正停。
 * - 页面隐藏暂停、恢复可见立即拉一次。
 * - 用 ref 保证请求不重叠；卸载清理 interval 与监听，pending 回调不再 setState。
 */
export function useOtaJobPolling(options: {
  enabled: boolean;
  intervalMs: number;
  load: () => Promise<boolean>;
  /** 外部强制刷新令牌：变化即立刻重拉一次（与内部 `refresh()` 等价）。 */
  refreshToken?: number;
}): () => void {
  const { enabled, intervalMs, load, refreshToken } = options;
  const loadRef = useRef(load);
  loadRef.current = load;
  const inFlightRef = useRef(false);
  const activeRef = useRef(false);
  const finalPendingRef = useRef(false);
  /**
   * 请求在途期间又被要求刷新（切筛选 / `refreshToken` 变化 / 点刷新按钮）。
   *
   * 早先这里直接 `return`，这次刷新就被**静默吞掉**了：表现为「点筛选没反应」，
   * 以及「导入建单成功后列表不更新，要手动刷新页面」。既然请求马上就要结束，
   * 记一笔、结束后补跑一次即可，代价只是一次串行请求。
   */
  const rerunPendingRef = useRef(false);
  const aliveRef = useRef(true);
  const [refreshKey, setRefreshKey] = useState(0);

  const run = useCallback(async () => {
    if (!aliveRef.current) return;
    if (inFlightRef.current) {
      rerunPendingRef.current = true;
      return;
    }
    inFlightRef.current = true;
    let active = activeRef.current;
    try {
      active = await loadRef.current();
    } catch {
      // 轮询失败保留上一次的活动判断，下一个周期再试；错误提示由 load 自己决定。
    } finally {
      inFlightRef.current = false;
    }
    if (!aliveRef.current) return;
    if (rerunPendingRef.current) {
      // 本轮结果可能已经是旧的（`load` 已换成新筛选/新令牌），以补跑的那次为准。
      rerunPendingRef.current = false;
      activeRef.current = active;
      void run();
      return;
    }
    if (!active && activeRef.current && !finalPendingRef.current) {
      finalPendingRef.current = true;
      window.setTimeout(() => {
        if (aliveRef.current) void run();
      }, 0);
      return;
    }
    activeRef.current = active;
    finalPendingRef.current = false;
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    if (!enabled) {
      return () => {
        aliveRef.current = false;
      };
    }
    void run();
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'visible' || !activeRef.current) return;
      void run();
    }, intervalMs);
    const onVisibility = () => {
      if (document.visibilityState === 'visible' && activeRef.current) void run();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      aliveRef.current = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
    // `load` 变化（筛选/分页切换）要立刻重新拉一次，不等下一个轮询周期；
    // `refreshToken` 变化同理——它承载的是「外部刚建了一单，列表里还没有它」。
  }, [enabled, intervalMs, run, refreshKey, refreshToken, load]);

  return useCallback(() => setRefreshKey((key) => key + 1), []);
}

/** 任务列表 tab：状态筛选 + 进度 + 详情/同步/重试入口。 */
export default function OtaReviewJobList({
  active = true,
  refreshToken,
  onOpenJob,
  onSync,
}: OtaReviewJobListProps) {
  const [status, setStatus] = useState('');
  const [page, setPage] = useState(1);
  const [items, setItems] = useState<OtaReviewImportJobView[]>([]);
  const [total, setTotal] = useState(0);
  const [totals, setTotals] = useState<OtaReviewTokenTotals | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState('');
  const [retrying, setRetrying] = useState('');

  const load = useCallback(async () => {
    try {
      const payload = await fetchOtaReviewJobs({
        status: status || undefined,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      });
      const rows = Array.isArray(payload.items) ? payload.items : [];
      const nextTotal = Number(payload.total ?? rows.length);
      setItems(rows);
      setTotal(nextTotal);
      setTotals(payload.totals ?? null);
      setError('');
      setLoaded(true);
      // 筛选后总数变少时当前页可能越界：退到最后一页（setPage 会触发下一次 load）。
      const pageCount = Math.max(1, Math.ceil(nextTotal / PAGE_SIZE));
      if (page > pageCount) {
        setPage(pageCount);
        return false;
      }
      return rows.some((job) => isOtaJobActive(job.status));
    } catch (caught: unknown) {
      setError(otaReviewErrorMessage(caught, '任务列表加载失败'));
      setLoaded(true);
      return false;
    }
  }, [status, page]);

  const refresh = useOtaJobPolling({
    enabled: active,
    intervalMs: OTA_JOB_LIST_POLL_MS,
    load,
    refreshToken,
  });

  /**
   * 建单成功后顺手把状态筛选复位。
   *
   * 新建的任务一定是 `queued`：用户若正停在「失败」或「成功」筛选上，哪怕列表重拉了
   * 也依然看不到它，又是一次「怎么没有」。建单成功本身就意味着「我要看刚建的这个」，
   * 所以只在令牌变化时复位一次，不干扰用户平时的筛选操作。
   */
  useEffect(() => {
    if (refreshToken === undefined) return;
    setStatus('');
    setPage(1);
  }, [refreshToken]);

  async function retry(job: OtaReviewImportJobView) {
    setRetrying(job.id);
    try {
      await retryOtaReviewJob(job.id, true);
      notify.success('已重新入队，正在重试失败行');
      refresh();
    } catch (caught: unknown) {
      notify.error(otaReviewErrorMessage(caught, '重试失败'));
    } finally {
      setRetrying('');
    }
  }

  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-[10px]">
      <div
        data-testid="ota-job-token-totals"
        className="flex flex-wrap items-end justify-between gap-[10px] rounded-[12px] bg-[#f8f8f6] px-[12px] py-[10px]"
      >
        <div>
          <div className="text-[10px] leading-none text-[#9a9a9f]">累计 Token 消耗（全部任务）</div>
          <div className="mt-[4px] text-[20px] font-semibold leading-none text-[#18181a]">
            {formatTokenAmount(totals?.total_tokens)}
          </div>
        </div>
        <div className="text-right text-[11px] leading-[16px] text-[#6d6d72]">
          <div>全部任务 {totals?.jobs ?? total} 个</div>
          <div>
            输入 {formatTokenAmount(totals?.prompt_tokens)} · 输出 {formatTokenAmount(totals?.completion_tokens)}
          </div>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-[6px] border-b-[0.5px] border-[#eef0f5] pb-[10px]">
        {STATUS_FILTERS.map((filter) => (
          <button
            key={filter.value}
            type="button"
            onClick={() => { setStatus(filter.value); setPage(1); }}
            className={`h-[26px] rounded-[8px] px-[10px] text-[11px] transition-colors ${
              status === filter.value
                ? 'bg-[#18181a] text-white'
                : 'border-[0.5px] border-[#e6e4df] text-[#4a4a4c] hover:bg-[#f6f7f9]'
            }`}
          >
            {filter.label}
          </button>
        ))}
        <button type="button" onClick={refresh} className={`ml-auto ${SMALL_BUTTON}`}>
          <RefreshCw className="size-[12px]" />
          刷新
        </button>
      </div>

      {error && (
        <div role="alert" className="rounded-[8px] bg-[#fdf7f7] px-[10px] py-[6px] text-[11px] text-[#c0392b]">
          {error}
        </div>
      )}

      {loaded && items.length === 0 && !error && (
        <div className="grid min-h-[200px] place-items-center rounded-[12px] border-[0.5px] border-dashed border-[#e6e4df] text-[12px] text-[#6d6d72]">
          暂无任务
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col gap-[8px] overflow-y-auto pr-[2px]">
        {items.map((job) => {
          const percent = Math.round((job.progress ?? 0) * 100);
          return (
            <section
              key={job.id}
              data-testid="ota-import-job-row"
              className="rounded-[12px] border-[0.5px] border-[#eef0f5] px-[12px] py-[10px]"
            >
              <div className="flex flex-wrap items-center gap-[8px]">
                <span className="min-w-0 flex-1 truncate text-[12px] font-medium text-[#18181a]" title={job.filename}>
                  {job.filename}
                </span>
                <span className="rounded-[4px] bg-[#f2f4f8] px-[6px] py-[1px] text-[10px] text-[#6b7280]">
                  {job.status}
                </span>
                <span className="text-[11px] text-[#6d6d72]">
                  {job.succeeded_rows ?? 0}/{job.total_rows ?? 0} 行
                </span>
              </div>
              <div className="mt-[6px] flex items-center gap-[8px]">
                <div className="h-[4px] min-w-0 flex-1 overflow-hidden rounded-full bg-[#f2f4f8]">
                  <div className="h-full rounded-full bg-[#18181a]" style={{ width: `${Math.max(0, Math.min(100, percent))}%` }} />
                </div>
                <span className="w-[34px] text-right text-[10px] text-[#9a9a9f]">{percent}%</span>
              </div>
              <div className="mt-[6px] flex flex-wrap items-center gap-[6px] text-[11px] text-[#6d6d72]">
                <span>阶段：{job.stage}</span>
                <span>耗时：{formatElapsedMs(job.elapsed_ms)}</span>
                <span title={`${job.total_tokens ?? 0} token`}>
                  Token：{formatTokenAmount(job.total_tokens)}
                </span>
                {isOtaJobActive(job.status) && <LoaderCircle className="size-[11px] animate-spin" />}
                {job.error && <span className="text-[#c0392b]">{job.error}</span>}
                <span className="ml-auto flex items-center gap-[6px]">
                  <button type="button" onClick={() => onOpenJob(job.id)} className={SMALL_BUTTON}>
                    查看详情
                  </button>
                  {job.status === 'failed' && (
                    <button
                      type="button"
                      onClick={() => void retry(job)}
                      disabled={retrying === job.id || isOtaJobActive(job.status)}
                      className={SMALL_BUTTON}
                    >
                      重试
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => onSync(job.id)}
                    disabled={job.status === 'queued' || job.status === 'running'}
                    className={SMALL_BUTTON}
                  >
                    {HEARTS_BUTTON_LABEL}
                  </button>
                </span>
              </div>
            </section>
          );
        })}
      </div>

      <div
        data-testid="ota-job-pagination"
        className="flex flex-wrap items-center justify-between gap-[8px] border-t-[0.5px] border-[#eef0f5] pt-[10px] text-[11px] text-[#6d6d72]"
      >
        <span>
          第 {page} / {pageCount} 页 · 共 {total} 个任务
        </span>
        <span className="flex items-center gap-[6px]">
          <button
            type="button"
            onClick={() => setPage((current) => Math.max(1, current - 1))}
            disabled={page <= 1}
            className={SMALL_BUTTON}
          >
            上一页
          </button>
          <button
            type="button"
            onClick={() => setPage((current) => Math.min(pageCount, current + 1))}
            disabled={page >= pageCount}
            className={SMALL_BUTTON}
          >
            下一页
          </button>
        </span>
      </div>
    </div>
  );
}
