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
} from '@/api/otaReview';
import { notify } from '@/components/ui';

export type OtaReviewJobListProps = {
  /** 只有 tab 处于激活态才轮询；切走后组件卸载，请求一并停止。 */
  active?: boolean;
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
}): () => void {
  const { enabled, intervalMs, load } = options;
  const loadRef = useRef(load);
  loadRef.current = load;
  const inFlightRef = useRef(false);
  const activeRef = useRef(false);
  const finalPendingRef = useRef(false);
  const aliveRef = useRef(true);
  const [refreshKey, setRefreshKey] = useState(0);

  const run = useCallback(async () => {
    if (!aliveRef.current || inFlightRef.current) return;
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
    // `load` 变化（筛选/分页切换）要立刻重新拉一次，不等下一个轮询周期。
  }, [enabled, intervalMs, run, refreshKey, load]);

  return useCallback(() => setRefreshKey((key) => key + 1), []);
}

/** 任务列表 tab：状态筛选 + 进度 + 详情/同步/重试入口。 */
export default function OtaReviewJobList({ active = true, onOpenJob, onSync }: OtaReviewJobListProps) {
  const [status, setStatus] = useState('');
  const [items, setItems] = useState<OtaReviewImportJobView[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState('');
  const [retrying, setRetrying] = useState('');

  const load = useCallback(async () => {
    try {
      const payload = await fetchOtaReviewJobs({ status: status || undefined, limit: 20, offset: 0 });
      const rows = Array.isArray(payload.items) ? payload.items : [];
      setItems(rows);
      setError('');
      setLoaded(true);
      return rows.some((job) => isOtaJobActive(job.status));
    } catch (caught: unknown) {
      setError(otaReviewErrorMessage(caught, '任务列表加载失败'));
      setLoaded(true);
      return false;
    }
  }, [status]);

  const refresh = useOtaJobPolling({ enabled: active, intervalMs: OTA_JOB_LIST_POLL_MS, load });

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

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-[10px]">
      <div className="flex flex-wrap items-center gap-[6px] border-b-[0.5px] border-[#eef0f5] pb-[10px]">
        {STATUS_FILTERS.map((filter) => (
          <button
            key={filter.value}
            type="button"
            onClick={() => setStatus(filter.value)}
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
          暂无导入任务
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
    </div>
  );
}
