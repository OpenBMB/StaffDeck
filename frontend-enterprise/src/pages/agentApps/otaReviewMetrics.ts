/**
 * OTA 任务列表的用量展示口径。
 *
 * token 量大且跨度大（几百 ~ 几百万），列表与顶部统计统一用紧凑写法：
 * - `< 1000` 原样显示；
 * - `≥ 1000` 用 `K`，`≥ 1,000,000` 用 `M`，均保留两位小数。
 *
 * 900,000 这类「四舍五入后变成 1000.00K」的边界会进位成 `M`，避免出现
 * `1000.00K` 这种读起来别扭的数。
 */
export function formatTokenAmount(value?: number | null): string {
  const tokens = Number(value ?? 0);
  if (!Number.isFinite(tokens) || tokens <= 0) return '0';
  if (tokens < 1000) return String(Math.round(tokens));
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2)}M`;
  const thousands = tokens / 1000;
  if (thousands >= 999.995) return `${(tokens / 1_000_000).toFixed(2)}M`;
  return `${thousands.toFixed(2)}K`;
}

/**
 * 耗时展示：`0` / 缺省显示 `—`（还没跑完任何批次）。
 *
 * - `< 1s` → `123ms`
 * - `< 1min` → `12.3s`
 * - `< 1h` → `2分05秒`
 * - 更长 → `1小时05分`
 */
export function formatElapsedMs(value?: number | null): string {
  const ms = Number(value ?? 0);
  if (!Number.isFinite(ms) || ms <= 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const totalSeconds = Math.round(ms / 1000);
  if (totalSeconds < 60) return `${(ms / 1000).toFixed(1)}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes < 60) return `${minutes}分${String(seconds).padStart(2, '0')}秒`;
  const hours = Math.floor(minutes / 60);
  return `${hours}小时${String(minutes % 60).padStart(2, '0')}分`;
}