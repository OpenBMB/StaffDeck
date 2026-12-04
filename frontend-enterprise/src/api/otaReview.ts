import { ApiError, api } from './client';

/**
 * OTA 渠道评价分析（Agent 广场 `ota-review` 能力）的前端 API。
 *
 * 企业端接口由后端 `/api/enterprise/agent-apps/ota-review:{run,api-access,catalog}` 提供，
 * 开放 API（`/api/v1/ota-review`）与企业端**同构**，所以这一份客户端也能给外部文档复用。
 *
 * 两条硬性约定（与后端一致，改一处就要改三处）：
 * 1. **请求体没有 `model_config_id`** —— 模型由服务端按功能统一配置，前端不选模型。
 * 2. **极性只有三个字面量**：`正向` / `负向` / `中性`。模型返回的 `positive` / `负面`
 *    在后端第 1 步就归一了，前端拿到的永远是这三种之一。
 */

/** 整条评价的极性结论。 */
export type ReviewPolarity = '正向' | '负向' | '中性';

/** 标签自带的极性（标签库里只有正/负两种，没有中性标签）。 */
export type ReviewTagPolarity = '正向' | '负向';

/** 单批上限（条）。与后端 `max_batch` 一致，`api-access` 可覆盖展示值。 */
export const OTA_REVIEW_MAX_BATCH = 200;

/** 单条上限（字）。超长由后端截断并置 `truncated`。 */
export const OTA_REVIEW_MAX_CHARS = 1500;

/** 单条最多标签数（1..6，默认 6）。 */
export const OTA_REVIEW_MAX_TAGS = 6;

/** 企业端端点（相对路径，`api` 客户端会拼上 `VITE_API_BASE_URL`）。 */
export const OTA_REVIEW_RUN_PATH = '/api/enterprise/agent-apps/ota-review:run';
export const OTA_REVIEW_API_ACCESS_PATH = '/api/enterprise/agent-apps/ota-review:api-access';
export const OTA_REVIEW_CATALOG_PATH = '/api/enterprise/agent-apps/ota-review:catalog';

/** 开放 API 的兜底值：仅在 `:api-access` 未就绪时用于占位，不作为权威值。 */
export const OTA_REVIEW_FALLBACK_SCOPE = 'ota-review:run';
export const OTA_REVIEW_FALLBACK_PATH = '/api/v1/ota-review';
export const OTA_REVIEW_FALLBACK_DOCS_PATH = '/api/v1/docs';

/**
 * 后端会返回的稳定错误码。前端只用于「翻译成人话」，不参与业务判断。
 *
 * 这些 code 走**响应头 `X-Error-Code`**（body 仍是 `{detail}`，与 `agent_apps`
 * 其他接口一致）；`ApiError` 会把它读进 `error.code`。
 */
export const OTA_REVIEW_ERROR_CODES = {
  /** 请求形状不合法：reviews 空 / 超 200 条 / max_tags 越界 / text 非字符串（HTTP 400）。 */
  INVALID_REQUEST: 'INVALID_REQUEST',
  /** 标签库未加载 / `content_sha1` 校验失败（HTTP 409）。 */
  CATALOG_NOT_READY: 'CATALOG_NOT_READY',
  /** 功能级模型未配置或被停用（HTTP 503）。 */
  FEATURE_MODEL_NOT_CONFIGURED: 'FEATURE_MODEL_NOT_CONFIGURED',
  /** 缺 scope（HTTP 403）。 */
  INSUFFICIENT_SCOPE: 'INSUFFICIENT_SCOPE',
  /** 上游模型报错（HTTP 502）/ 超时（HTTP 504）。 */
  MODEL_UPSTREAM_ERROR: 'MODEL_UPSTREAM_ERROR',
  MODEL_TIMEOUT: 'MODEL_TIMEOUT',
  /** 全部条目分析失败（HTTP 502）。 */
  OTA_REVIEW_FAILED: 'OTA_REVIEW_FAILED',
} as const;

/** 请求里的一条评价。`id` 由前端生成并原样回传，用于把结果对回输入行。 */
export type OtaReviewRequestItem = {
  id: string;
  text: string;
  /** 可选渠道（携程 / 美团 / 抖音 / 大众点评），后端原样回显，不参与判定。 */
  channel?: string;
  /** 可选门店标识，后端原样回显，不参与判定。 */
  store_id?: string;
};

export type OtaReviewBatchRequest = {
  reviews: OtaReviewRequestItem[];
  /** 1..6，缺省 6。 */
  max_tags?: number;
  /** 仅用于一致性校验：与服务端不一致时进 `warnings`，不拒绝。 */
  catalog_version?: string;
};

/** 一个标签：三级结构 + 自带极性 + 对外稳定标识。 */
export type ReviewTag = {
  /** 维度 / 分类 / 明细的稳定编码（`D1` / `D1-C1` / `T001`），后端全量下发。 */
  dimension_code?: string;
  category_code?: string;
  detail_code?: string;
  dimension: string;
  category: string;
  detail: string;
  polarity: ReviewTagPolarity;
};

/** 单条结果。失败时 `error` 有值、`polarity` 为 null、`tags` 为空数组。 */
export type ReviewResult = {
  id: string;
  text: string;
  /** 原样回显（调用方传了才有）。 */
  channel?: string | null;
  /** 原样回显（调用方传了才有）。 */
  store_id?: string | null;
  polarity: ReviewPolarity | null;
  /** 原文超过单条上限，后端分析的是截断后的文本。 */
  truncated?: boolean;
  tags: ReviewTag[];
  reason?: string;
  /** 置信度偏低（模型自评），仅用于展示提示，不改变极性结论。 */
  low_confidence?: boolean;
  error?: string | null;
};

/** 本批次的耗时与成功/失败计数（token 用量在后端用量表里，不走这个通道）。 */
export type OtaReviewUsage = {
  total?: number;
  succeeded?: number;
  failed?: number;
  elapsed_ms?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
};

/** 本次调用实际用的模型（不含 key）。前端只做展示，不接受选择。 */
export type OtaReviewModelInfo = {
  feature_key?: string;
  model_id?: string;
  model?: string;
};

export type OtaReviewBatchResponse = {
  /** 全部条目都成功才是 true；单条失败时仍返回 200，但这里是 false。 */
  ok: boolean;
  catalog_version: string;
  /** 实际用的模型；老后端可能没有这个字段，所以是可选的。 */
  model?: OtaReviewModelInfo;
  results: ReviewResult[];
  /** 批次耗时与成功/失败计数。 */
  usage?: OtaReviewUsage;
  warnings: string[];
};

/** 「API 接入」示例所需的接入信息。`public_base_url` 可能为空（同源部署）。 */
export type OtaReviewApiAccess = {
  /** 功能键，恒为 `ota-review`；后端用作配置维度与用量统计的一等公民。 */
  feature_key?: string;
  required_scope: string;
  endpoint_path: string;
  docs_path: string;
  public_base_url: string;
  catalog_version: string;
  /** 标签库产物自身的校验指纹（排查「前后端口径不一致」时用）。 */
  content_sha1?: string;
  max_batch: number;
  max_chars: number;
  /** 单条最多标签数（业务硬上限 6，配置只能收紧）。 */
  max_labels?: number;
  /** 当前生效的模型（只展示，不接受选择）。 */
  model_id?: string;
  model?: string;
  /** 配置侧的安全告警（如明文 key、文件权限过宽），需要展示给管理员看。 */
  warnings: string[];
};

/**
 * 标签库里的一条明细（`:catalog` 的返回项）。
 *
 * 后端下发的是**原始标签树**（`dimensions[].categories[].details[]`，每项带
 * `detail_code` / `detail` / `polarity` / `keywords` / `examples`），
 * 这里把它拍平成前端好用的列表形态，`flattenOtaReviewCatalog()` 负责转换。
 */
export type OtaReviewCatalogTag = {
  dimension_code?: string;
  dimension: string;
  category_code?: string;
  category: string;
  detail_code: string;
  detail: string;
  polarity: ReviewTagPolarity;
  keywords: string[];
  examples: string[];
};

export type OtaReviewCatalogStats = {
  dimensions: number;
  categories: number;
  details: number;
  /** 正 / 负向明细各多少条（标签库是成对设计的，两个数一般相等）。 */
  polarity_positive?: number;
  polarity_negative?: number;
  keywords_items?: number;
  examples_items?: number;
};

/** `:catalog` 里的一级维度（原始树形，`details` 有值）。 */
export type OtaReviewCatalogDimension = {
  dimension_code: string;
  dimension: string;
  categories: OtaReviewCatalogCategory[];
};

export type OtaReviewCatalogCategory = {
  category_code: string;
  category: string;
  details: OtaReviewCatalogDetail[];
};

export type OtaReviewCatalogDetail = {
  detail_code: string;
  detail: string;
  polarity: ReviewTagPolarity;
  keywords: string[];
  examples: string[];
};

/** `:catalog` 的完整响应（原始标签树 + 统计 + 指纹）。 */
export type OtaReviewCatalog = {
  catalog_version: string;
  content_sha1: string;
  stats: OtaReviewCatalogStats;
  /** 原始三级标签树，与后端产物 JSON 同构（`meta` 之外的 `dimensions`）。 */
  dimensions: OtaReviewCatalogDimension[];
  /**
   * 拍平后的明细列表。
   *
   * 后端只下发 `dimensions`；这个字段由 `flattenOtaReviewCatalog()` 现算，
   * 方便前端做「标签库预览 / 按明细计数」这类不关心层级的地方。
   */
  tags: OtaReviewCatalogTag[];
};

/** 把后端的原始三级标签树拍平成明细列表（缺字段的脏数据直接跳过，不抛）。 */
export function flattenOtaReviewCatalog(
  dimensions: OtaReviewCatalogDimension[] | undefined,
): OtaReviewCatalogTag[] {
  const rows: OtaReviewCatalogTag[] = [];
  for (const dimension of dimensions ?? []) {
    for (const category of dimension?.categories ?? []) {
      for (const detail of category?.details ?? []) {
        if (!detail?.detail) continue;
        rows.push({
          dimension_code: dimension.dimension_code,
          dimension: dimension.dimension ?? '',
          category_code: category.category_code,
          category: category.category ?? '',
          detail_code: detail.detail_code ?? '',
          detail: detail.detail,
          polarity: detail.polarity,
          keywords: Array.isArray(detail.keywords) ? detail.keywords : [],
          examples: Array.isArray(detail.examples) ? detail.examples : [],
        });
      }
    }
  }
  return rows;
}

/** 稳定错误码（大写下划线形态，与 `api/client` 的解析口径一致）。 */
const STABLE_ERROR_CODE_PATTERN = /^[A-Z][A-Z0-9_]+$/;

function stableCode(value: unknown): string | undefined {
  return typeof value === 'string' && STABLE_ERROR_CODE_PATTERN.test(value) ? value : undefined;
}

/**
 * 取出错误里的稳定错误码。
 *
 * `ApiError` 已经解析过 `{code, message}` / `{detail:{code, message}}` 两种形态，
 * 这里只是把它收敛成 `string | undefined`，避免上层到处 `instanceof`。
 */
export function otaReviewErrorCode(error: unknown): string | undefined {
  if (error instanceof ApiError) {
    return stableCode(error.code) ?? stableCode(error.message);
  }
  return typeof error === 'string' ? stableCode(error) : undefined;
}

function errorText(error: unknown): string {
  if (typeof error === 'string') return error;
  return error instanceof Error ? error.message : '';
}

/**
 * 把后端错误翻译成用户能看懂的一句话。
 *
 * 未知错误原样透出后端文案（比「操作失败」有用得多）；空文案才用兜底值。
 */
export function otaReviewErrorMessage(error: unknown, fallback: string): string {
  const code = otaReviewErrorCode(error);
  if (code === OTA_REVIEW_ERROR_CODES.CATALOG_NOT_READY) {
    return '标签库尚未就绪（版本缺失或校验失败），当前无法分析，请联系平台维护者执行标签库转换脚本';
  }
  if (code === OTA_REVIEW_ERROR_CODES.FEATURE_MODEL_NOT_CONFIGURED) {
    return '该功能尚未配置模型，请联系平台维护者补充功能级模型配置';
  }
  if (code === OTA_REVIEW_ERROR_CODES.INSUFFICIENT_SCOPE) {
    return '当前 API 密钥缺少 ota-review:run 权限，请在「API 密钥」中补充';
  }
  if (code === OTA_REVIEW_ERROR_CODES.MODEL_TIMEOUT) {
    return '模型调用超时，请稍后重试或减小批量';
  }
  if (
    code === OTA_REVIEW_ERROR_CODES.MODEL_UPSTREAM_ERROR ||
    code === OTA_REVIEW_ERROR_CODES.OTA_REVIEW_FAILED
  ) {
    return '模型服务暂时不可用，请稍后重试；连续失败请联系平台维护者';
  }
  // 400 的 `INVALID_REQUEST` 文案由后端给得很具体（哪个字段、第几条），直接透出更好
  if (error instanceof ApiError && error.status === 429) {
    return '请求过于频繁，请稍后重试或减小批量';
  }
  return errorText(error) || fallback;
}

/** 标签库未就绪（`409 CATALOG_NOT_READY`）：页面要禁用「开始分析」并给黄条。 */
export function isOtaReviewCatalogNotReady(error: unknown): boolean {
  if (otaReviewErrorCode(error) === OTA_REVIEW_ERROR_CODES.CATALOG_NOT_READY) return true;
  return error instanceof ApiError && error.status === 409;
}

/** 用户主动取消（AbortController）。上层据此回空态而不是报错。 */
export function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === 'AbortError';
}

/**
 * 批量打标。
 *
 * `signal` 用于「取消」按钮：`AbortController.abort()` 之后 fetch 会以 `AbortError` 拒绝，
 * 上层用 `isAbortError()` 区分「用户取消」与「真的失败」。
 */
export function runOtaReview(
  body: OtaReviewBatchRequest,
  signal?: AbortSignal,
): Promise<OtaReviewBatchResponse> {
  return api.postWithSignal<OtaReviewBatchResponse>(OTA_REVIEW_RUN_PATH, body, signal);
}

/** 「API 接入」弹窗要展示的 scope / 端点 / 上限 / 版本。 */
export function fetchOtaReviewApiAccess(): Promise<OtaReviewApiAccess> {
  return api.get<OtaReviewApiAccess>(OTA_REVIEW_API_ACCESS_PATH);
}

/**
 * 全量标签树（7 维度 / 24 分类 / 54 明细）。
 *
 * 后端下发的是**原始三级树**（`dimensions[].categories[].details[]`），这里顺手拍平成
 * `tags`（明细列表），调用方不用自己递归。标签库未就绪时后端返回 409
 * `CATALOG_NOT_READY`，调用方用 `isOtaReviewCatalogNotReady()` 判断，而不是看 message 文本。
 */
export function fetchOtaReviewCatalog(): Promise<OtaReviewCatalog> {
  return api
    .get<Omit<OtaReviewCatalog, 'tags'> & { tags?: OtaReviewCatalogTag[] }>(OTA_REVIEW_CATALOG_PATH)
    .then((payload) => ({
      catalog_version: payload.catalog_version ?? '',
      content_sha1: payload.content_sha1 ?? '',
      stats: {
        dimensions: payload.stats?.dimensions ?? 0,
        categories: payload.stats?.categories ?? 0,
        details: payload.stats?.details ?? 0,
        polarity_positive: payload.stats?.polarity_positive,
        polarity_negative: payload.stats?.polarity_negative,
        keywords_items: payload.stats?.keywords_items,
        examples_items: payload.stats?.examples_items,
      },
      dimensions: Array.isArray(payload.dimensions) ? payload.dimensions : [],
      tags: Array.isArray(payload.tags) ? payload.tags : flattenOtaReviewCatalog(payload.dimensions),
    }));
}