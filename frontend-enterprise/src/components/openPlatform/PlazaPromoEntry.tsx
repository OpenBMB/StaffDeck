import { cn } from '@/lib/utils';

/**
 * 开放广场顶部引流入口。
 *
 * 落点是内网的 Mystique 演示页，用绝对 URL 而非站内路由：目标是「从这里把
 * 人送出去」，而不是在当前工作区里再开一个页面。新窗口打开，原广场保持不动。
 *
 * 修改落点只需改 `PROMO_ENTRY_URL` 一处。
 */
export const PROMO_ENTRY_URL = 'http://10.179.0.202:8080/';

type PlazaPromoEntryProps = {
  className?: string;
};

/**
 * 广场分类胶囊栏右侧的引流 CTA：「火爆」徽标 + Mystique 品牌标记。
 *
 * 视觉取向是「全页面唯一的深色块」：广场主体是一排白卡，深色条在浅色底上
 * 自然成为视线终点，不需要靠放大尺寸去抢位置。红色只用在「火爆」徽标上——
 * 它承担语义（热、在涨），不参与整条的主色，避免和 teal 强调色打架。
 *
 * 三处动效都落在装饰层，且全局 `prefers-reduced-motion` 兜底会把它们压到瞬时：
 *   1. 徽标外的脉冲环（持续，慢）
 *   2. 深色底上的暖色光晕缓慢漂移（持续，慢）
 *   3. hover 抬升 + 箭头右移（跟随交互）
 */
export function PlazaPromoEntry({ className }: PlazaPromoEntryProps) {
  return (
    <a
      href={PROMO_ENTRY_URL}
      target="_blank"
      rel="noopener noreferrer"
      title={PROMO_ENTRY_URL}
      aria-label="进入 Mystique 全站热门体验页，在新窗口打开"
      data-testid="plaza-promo-entry"
      className={cn(
        'plaza-promo group relative inline-flex h-[38px] shrink-0 items-center gap-[10px] overflow-hidden rounded-full bg-[#18181a] pl-[5px] pr-[13px] shadow-[0_6px_18px_rgba(17,17,17,0.16)]',
        'transition-[transform,box-shadow] duration-300 ease-out hover:-translate-y-[1px] hover:shadow-[0_10px_26px_rgba(17,17,17,0.24)]',
        'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#18181a]/35 focus-visible:ring-offset-2',
        className,
      )}
    >
      {/* 暖色光晕：只在底部缓慢漂移，不压过文字 */}
      <span aria-hidden className="plaza-promo-glow pointer-events-none absolute inset-0" />

      {/* 「火爆」徽标 + 外部脉冲环 */}
      <span className="relative flex h-[28px] shrink-0 items-center gap-[4px] rounded-full bg-[linear-gradient(135deg,#ff6a3d_0%,#ff2d55_100%)] px-[9px] text-white">
        <span aria-hidden className="plaza-promo-pulse absolute inset-0 rounded-full" />
        <svg
          viewBox="0 0 24 24"
          className="relative size-[12px]"
          fill="currentColor"
          aria-hidden
        >
          <path d="M12.6 2c.4 2.6-.5 4.3-2 5.9C8.9 9.7 7.3 11.5 7.3 14c0 3 2.4 5.4 5.4 5.4S18 17 18 14c0-1.5-.5-2.8-1.3-3.9-.3 1-.9 1.7-1.7 2.2.5-2.9 0-6.9-2.4-10.3z" />
        </svg>
        <span className="relative font-mono text-[10px] font-bold tracking-[0.06em]">
          火爆
        </span>
      </span>

      {/* 品牌标识：Mystique 图标（源自 mystique 项目 frontend/public/favicon/main.png，
          原图是纯黑透明底；这里用 brightness-0 invert 转成白色，不改动源文件，
          以后换图只需替换 public/mystique-mark.png） */}
      <img
        src="/mystique-mark.png"
        alt=""
        aria-hidden
        width={16}
        height={16}
        className="relative size-[16px] shrink-0 brightness-0 invert"
      />
      <span className="relative whitespace-nowrap text-[12.5px] font-medium tracking-[-0.01em] text-white">
        Mystique
      </span>

      {/* 分隔点 + 动作词：窄屏下整体裁掉，只留「火爆 + Mystique」 */}
      <span aria-hidden className="relative hidden h-[3px] w-[3px] rounded-full bg-white/30 min-[420px]:block" />
      <span className="relative hidden whitespace-nowrap font-mono text-[11px] text-white/60 min-[420px]:block">
        立即进入
      </span>

      <svg
        viewBox="0 0 24 24"
        className="relative size-[13px] shrink-0 text-white/75 transition-transform duration-300 group-hover:translate-x-[2px] group-hover:text-white"
        fill="none"
        stroke="currentColor"
        strokeWidth={2.2}
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden
      >
        <path d="M5 12h13M13 6l6 6-6 6" />
      </svg>
    </a>
  );
}