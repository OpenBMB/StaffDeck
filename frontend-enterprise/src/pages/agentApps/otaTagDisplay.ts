import type { ReviewTag, ReviewTagPolarity } from '@/api/otaReview';

/**
 * 标签 chip 的共用展示口径。
 *
 * 抽成独立模块的原因是依赖方向：`OtaReviewWorkspace` 已经 import 了
 * `OtaReviewJobDetail`，详情再反向 import 工作台就会成环（构建直接挂）。所以配色与
 * 文案规则必须落在一个**谁都不依赖**的叶子模块里，两边都从这里取。
 *
 * 这里是标签 chip 的**唯一**配色来源：不要在调用处再写一遍色值，否则工作台与详情
 * 会慢慢漂成两套绿/红。
 */

/** 标签 chip 的配色：正向绿 / 负向红（与工作台结果卡一致，不要另起色板）。 */
export const TAG_CHIP_CLASS: Record<ReviewTagPolarity, string> = {
  正向: 'border-[#cfe7dc] bg-[#f2faf5] text-[#1a7f4b]',
  负向: 'border-[#f3d0d0] bg-[#fdf3f3] text-[#c0392b]',
};

/** 极性缺失或预期外取值时的兜底配色（中性灰）：宁可不上色，也不要误染成正向绿。 */
export const TAG_CHIP_FALLBACK = 'border-[#e6e8ee] bg-[#f2f4f8] text-[#6b7280]';

/**
 * 取 chip 配色：只认 `正向` / `负向`，其它一律灰色兜底。
 *
 * 详情页的标签来自 `analysis_json`（`Record<string, unknown>`），极性可能是脏值，
 * 因此这里收 `string | null | undefined` 而不是 `ReviewTagPolarity`。
 */
export function tagChipClass(polarity?: string | null): string {
  if (polarity === '正向' || polarity === '负向') return TAG_CHIP_CLASS[polarity];
  return TAG_CHIP_FALLBACK;
}

/** 标签在界面里的写法：`维度-分类-明细`（层级用 `-` 连接，不是 `>`）。 */
export function formatTag(tag: Pick<ReviewTag, 'dimension' | 'category' | 'detail'>): string {
  return [tag.dimension, tag.category, tag.detail].filter(Boolean).join('-');
}
