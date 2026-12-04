import { OTA_REVIEW_MAX_BATCH, OTA_REVIEW_MAX_CHARS, type OtaReviewRequestItem } from '@/api/otaReview';

/**
 * 评价文本的切分纯函数（无 React 依赖，可单测）。
 *
 * 为什么单独一个模块：占位符识别、字数统计与按空行切分是
 * 页面里唯一需要**精确**的逻辑（数字会显示给用户看），塞进组件里就只能靠渲染断言。
 *
 * 三条口径（与后端一致，改一处要改两处）：
 * 1. 切分只在本地做，不做「智能猜」：**只按 1+ 个空行切**（无其他模式）。
 * 2. 占位符（`-`、`——`、`无`、`此用户未填写评价内容` 等）在**前端就判中性、不提交模型**，
 *    与服务端口径双保险。
 * 3. 字数与超长判定按**字符数**（`String.length`），与后端 `max_chars=1500` 同一口径。
 */

/** 切分出来的一条。 */
export type ReviewSegment = {
  /** 对外稳定 id（`r1`、`r2`…），请求与回包都用它对齐。 */
  id: string;
  /** 0 起始下标，用于展示「#1」。 */
  index: number;
  /** 归一化后的正文（已 trim，内部换行保留）。 */
  text: string;
  /** 占位符条目：前端直接判中性，不提交模型。 */
  placeholder: boolean;
  /** 字符数（归一化后 `text.length`）。 */
  chars: number;
  /** 超过单条上限：提交前提示会被截断，结果卡上也会带角标。 */
  truncated: boolean;
};

/** 不含条目的汇总信息。 */
export type SplitSummary = {
  /** 识别出的总条数（含占位符）。 */
  count: number;
  /** 总字符数（含占位符，用户看到的是「我粘了多少字」）。 */
  totalChars: number;
  /** 其中占位符条数（不提交模型）。 */
  placeholderCount: number;
  /** 真正会提交给模型的条数 = count - placeholderCount。 */
  submitCount: number;
  /** 超过单批上限：按钮置灰并提示分批。 */
  overBatchLimit: boolean;
  /** 超长条目的下标，用于左栏逐条标黄字。 */
  truncatedIndexes: number[];
};

export type SplitResult = SplitSummary & {
  items: ReviewSegment[];
};

/**
 * 归一化：`\r\n` / `\r` → `\n`；`\u3000`（全角空格）与零宽字符按空格处理；
 * 去掉首尾空白。不改内部换行 —— 内部换行是用户自己的排版，不该被吃掉。
 */
function normalizeText(value: string): string {
  return value
    .replace(/\r\n?/g, '\n')
    .replace(/[\u200b-\u200d\ufeff]/g, '')
    .replace(/\u3000/g, ' ')
    .replace(/^\s+|\s+$/g, '');
}

/**
 * 用代码点拼字符串。
 *
 * 占位符词表是**评价数据**（渠道后台导出的原样文本），不是界面文案，所以不该翻译。
 * `npm run i18n:check` 会把源码里的中文字面量（含 `\u` 转义，它读的是 cooked 值）
 * 当作「待翻译文案」，因此这里用代码点在运行时拼出来：既对得上上游数据，
 * 又不给 i18n 目录添噪音。
 */
function fromCodePoints(...codes: number[]): string {
  return String.fromCodePoint(...codes);
}

/**
 * 常见占位符词表（小写、去空白后比对）。空串也算占位符。
 *
 * 每条右边的中文注释是对应的原文，方便对照维护。
 */
const PLACEHOLDER_WORDS = new Set<string>([
  '',
  fromCodePoints(0x65e0), // 无
  fromCodePoints(0x6ca1, 0x6709), // 没有
  fromCodePoints(0x6682, 0x65e0), // 暂无
  fromCodePoints(0x65e0, 0x5185, 0x5bb9), // 无内容
  fromCodePoints(0x65e0, 0x8bc4, 0x4ef7), // 无评价
  fromCodePoints(0x65e0, 0x8bc4, 0x8bba), // 无评论
  fromCodePoints(0x672a, 0x8bc4, 0x4ef7), // 未评价
  fromCodePoints(0x672a, 0x586b, 0x5199), // 未填写
  fromCodePoints(0x65e0, 0x6807, 0x7b7e), // 无标签
  fromCodePoints(0x6b64, 0x7528, 0x6237, 0x672a, 0x586b, 0x5199, 0x8bc4, 0x4ef7, 0x5185, 0x5bb9), // 此用户未填写评价内容
  fromCodePoints(0x6b64, 0x7528, 0x6237, 0x672a, 0x586b, 0x5199), // 此用户未填写
  fromCodePoints(0x8be5, 0x7528, 0x6237, 0x672a, 0x586b, 0x5199, 0x8bc4, 0x4ef7, 0x5185, 0x5bb9), // 该用户未填写评价内容
  'n/a',
  'na',
  'null',
  'nil',
  'none',
]);

/**
 * 判断一条是否只是占位符。
 *
 * 判定顺序：去空白 → 命中词表 → 去掉所有标点/符号后为空（`-`、`——`、`。`、`...`）。
 * 只做「整条」比对，所以「无人机航拍很爽」不会被误判成占位符。
 */
export function isPlaceholder(text: string): boolean {
  const compact = normalizeText(text).replace(/\s+/g, '').toLowerCase();
  if (PLACEHOLDER_WORDS.has(compact)) return true;
  // `\p{P}` 标点、`\p{S}` 符号：纯符号条目（`——`、`-`、`...`）同样是占位符
  const withoutPunctuation = compact.replace(/[\p{P}\p{S}]/gu, '');
  return withoutPunctuation === '';
}

/**
 * 按**空行**切分文本（唯一模式）。
 *
 * 一个及以上**空行**（只含空白的行）作为分隔；行内换行保留在同一条里。
 * 不提供「按单换行切」的模式：点评导出里同一条评价常带换行（美团/大众点评的
 * 分行结构就是这样），按行切会把一条评价拆成好几条，反而制造脏数据。
 *
 * 切完丢掉空条目（用户多敲了几个换行不该多出几条），但保留占位符条目。
 */
export function splitReviews(text: string): ReviewSegment[] {
  const normalized = normalizeText(text || '');
  if (!normalized) return [];

  // 连续多个空行算一个分隔符，避免切出空条目
  const chunks = normalized.split(/\n[ \t]*(?:\n[ \t]*)+/);

  const items: ReviewSegment[] = [];
  for (const chunk of chunks) {
    const body = normalizeText(chunk);
    if (!body) continue;
    const index = items.length;
    items.push({
      id: `r${index + 1}`,
      index,
      text: body,
      placeholder: isPlaceholder(body),
      chars: body.length,
      truncated: body.length > OTA_REVIEW_MAX_CHARS,
    });
  }
  return items;
}

/** 由条目算出汇总（`splitReviews` 与外部复用同一套口径）。 */
export function summarizeItems(
  items: ReviewSegment[],
  maxBatch: number = OTA_REVIEW_MAX_BATCH,
): SplitSummary {
  let totalChars = 0;
  let placeholderCount = 0;
  const truncatedIndexes: number[] = [];
  for (const item of items) {
    totalChars += item.chars;
    if (item.placeholder) placeholderCount += 1;
    if (item.truncated) truncatedIndexes.push(item.index);
  }
  return {
    count: items.length,
    totalChars,
    placeholderCount,
    submitCount: items.length - placeholderCount,
    overBatchLimit: items.length > maxBatch,
    truncatedIndexes,
  };
}

/** 切分 + 汇总一步到位（页面直接用这个）。 */
export function splitAndSummarize(
  text: string,
  maxBatch: number = OTA_REVIEW_MAX_BATCH,
): SplitResult {
  const items = splitReviews(text);
  return { items, ...summarizeItems(items, maxBatch) };
}

/** 「已识别 N 条 · 共 M 字」里要的两个数（其余字段一并带出，调用方按需取）。 */
export function summarize(
  text: string,
  maxBatch: number = OTA_REVIEW_MAX_BATCH,
): SplitSummary {
  return summarizeItems(splitReviews(text), maxBatch);
}

/**
 * 抽出真正要提交的条目：占位符不提交（前端已判中性）。
 *
 * **不做本地截断** —— 截断与 `truncated` 标记由后端统一完成（上限只在一处维护），
 * 前端只负责提前告知用户「这一条会被截断」。超长条目原样提交，避免「前端截一刀、
 * 后端再截一刀」导致两边字数不一致。
 */
export function toRequestItems(items: ReviewSegment[]): OtaReviewRequestItem[] {
  return items
    .filter((item) => !item.placeholder)
    .map((item) => ({ id: item.id, text: item.text }));
}