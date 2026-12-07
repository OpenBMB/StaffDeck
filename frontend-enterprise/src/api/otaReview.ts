import { ApiError, api, type UploadProgressStage } from './client';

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
  // 预览接口**不校验**租户并发上限（不占名额），所以「预览成功 → 点确认导入才 400
  // IMPORT_TOO_MANY_RUNNING_JOBS」是正常路径，不是文件有问题。透出后端原文容易被
  // 理解成「我的 Excel 有错」，这里固定成一句方向明确的话。
  if (code === OTA_IMPORT_ERROR_CODES.IMPORT_TOO_MANY_RUNNING_JOBS) {
    return '有进行中的导入任务，请等待完成后再试';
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

/* ==========================================================================
 * Excel 导入增量（ARCH-v2 §3.4 / §3.8）
 *
 * 与 v1 的边界：这里只追加端点与类型，v1 的请求/响应形状一行不改。
 * 企业端 `OtaReviewError` 把稳定 code 放在 `X-Error-Code` 响应头，body
 * 只有 `{detail}`；`ApiError` 已经把它读进 `error.code`，上层只按 code 分支。
 * ========================================================================== */

export const OTA_REVIEW_IMPORT_PATH = '/api/enterprise/agent-apps/ota-review:import';
/**
 * 只解析、不建单的预览端点（两阶段导入的第 1 步）。
 *
 * 与 `:import` 同一个 multipart 契约、同一套错误码，但**不落库、不入队**：
 * 用户点了「确认导入」才走 `:import` 真正建单。
 */
export const OTA_REVIEW_IMPORT_PREVIEW_PATH =
  '/api/enterprise/agent-apps/ota-review:import:preview';
export const OTA_REVIEW_JOBS_PATH = '/api/enterprise/agent-apps/ota-review:jobs';
export const OTA_REVIEW_IMPORT_PROFILES_PATH =
  '/api/enterprise/agent-apps/ota-review:import-profiles';
export const OTA_REVIEW_SYNC_PATH = '/api/enterprise/agent-apps/ota-review:sync';
export const OTA_REVIEW_SYNC_INLINE_PATH = '/api/enterprise/agent-apps/ota-review:sync-inline';

/** 与后端 `ota_review_import_max_bytes` 默认值一致（20MB）。 */
export const OTA_IMPORT_MAX_BYTES = 20 * 1024 * 1024;
/** 轮询间隔：列表 5s / 详情 2s（ARCH-v2 §3.9）。 */
export const OTA_JOB_LIST_POLL_MS = 5000;
export const OTA_JOB_DETAIL_POLL_MS = 2000;

/**
 * 4 条 HEARTS 文案的**唯一定义处**（共享知识第 10 条）。
 *
 * 后端占位实现期间文案逐字不改；组件一律引用这些常量，不得复制字面量。
 */
export const HEARTS_BUTTON_LABEL = '同步至 HEARTS 系统';
export const HEARTS_SUCCESS_MESSAGE = '已同步至 HEARTS 系统';
export const HEARTS_NOT_CONFIGURED_MESSAGE = 'HEARTS 系统地址尚未配置，请联系管理员';
export const IMPORT_CREATED_MESSAGE = '任务已创建，可在「任务列表」查看进度';

/** 失败文案的模板函数：仍然只有一处定义，占位符由调用方给。 */
export function heartsFailureMessage(reason: string): string {
  return `同步至 HEARTS 系统失败：${reason}，可重试`;
}

/** 同步结果里没有更具体原因时的兜底（仍由本文件统一出文案）。 */
const HEARTS_FAILURE_FALLBACK_REASON = '请稍后重试';

/** 新增业务错误码：同样走 `X-Error-Code`，前端按 code 而不是中文 detail 分支。 */
export const OTA_IMPORT_ERROR_CODES = {
  IMPORT_FILE_INVALID: 'IMPORT_FILE_INVALID',
  IMPORT_TOO_LARGE: 'IMPORT_TOO_LARGE',
  IMPORT_TOO_MANY_RUNNING_JOBS: 'IMPORT_TOO_MANY_RUNNING_JOBS',
  IMPORT_PROFILE_NOT_MATCHED: 'IMPORT_PROFILE_NOT_MATCHED',
  IMPORT_COLUMN_MAP_INVALID: 'IMPORT_COLUMN_MAP_INVALID',
  IMPORT_EMPTY_SHEET: 'IMPORT_EMPTY_SHEET',
  IMPORT_JOB_NOT_FOUND: 'IMPORT_JOB_NOT_FOUND',
  IMPORT_JOB_RUNNING: 'IMPORT_JOB_RUNNING',
  IMPORT_NO_RETRYABLE_ROWS: 'IMPORT_NO_RETRYABLE_ROWS',
  IMPORT_ANALYSIS_NOT_FINISHED: 'IMPORT_ANALYSIS_NOT_FINISHED',
  IMPORT_SYNC_NO_RESULT: 'IMPORT_SYNC_NO_RESULT',
  IMPORT_INLINE_TOO_MANY_RESULTS: 'IMPORT_INLINE_TOO_MANY_RESULTS',
  HEARTS_NOT_CONFIGURED: 'HEARTS_NOT_CONFIGURED',
  HEARTS_URL_OVERRIDE_DISABLED: 'HEARTS_URL_OVERRIDE_DISABLED',
} as const;

/** 任务/行的活动状态：只有这些状态需要继续轮询。 */
export const OTA_JOB_ACTIVE_STATUSES = ['queued', 'running'] as const;

export function isOtaJobActive(status: string | undefined): boolean {
  return status === 'queued' || status === 'running';
}

/** 评分解析器：`float_0_5` 数值 / `star_cn_1_5` 星标 / `none` 不解析。 */
export type ScoreParserId = 'float_0_5' | 'star_cn_1_5' | 'none';

/** P1 手工列映射：值是**原表头字符串**，不是列序号。 */
export type OtaReviewImportColumnMap = {
  score_parser: ScoreParserId;
  content: string;
  rating?: string | null;
  store?: string | null;
  city?: string | null;
  review_time?: string | null;
  reply?: string[];
};

export type OtaReviewProfileView = {
  id: string;
  name: string;
  channel: string;
  sheet_name_hint?: string;
  score_parser: ScoreParserId;
  required_headers?: string[];
  optional_headers?: string[];
  semantic_fields?: Record<string, { headers?: string[]; aliases?: string[]; multi?: boolean }>;
};

export type OtaReviewImportJobView = {
  id: string;
  filename: string;
  status: string;
  stage: string;
  progress?: number;
  total_rows?: number;
  succeeded_rows?: number;
  failed_rows?: number;
  synced_rows?: number;
  sync_status?: string;
  error?: string | null;
  metadata_json?: Record<string, unknown>;
  /** 任务累计 token 用量（重试继续累加，反映真实花费）。 */
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
  /** 累计模型分析耗时（毫秒）；0 表示还没有跑完任何批次。 */
  elapsed_ms?: number;
};

/** 列表页顶部累计：当前租户**全部**导入任务，与状态筛选无关。 */
export type OtaReviewTokenTotals = {
  jobs: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
};

export type OtaReviewImportRowView = {
  row_index: number;
  excel_row: number;
  content: string;
  rating_normalized?: number | null;
  analysis_status?: string;
  analysis_json?: Record<string, unknown>;
  sync_status?: string;
  source_fields_json?: Record<string, unknown> | null;
};

export type OtaReviewImportJobListResponse = {
  items?: OtaReviewImportJobView[];
  total?: number;
  limit?: number;
  offset?: number;
  totals?: OtaReviewTokenTotals;
};

export type OtaReviewImportJobDetailResponse = {
  job?: OtaReviewImportJobView;
  rows?: OtaReviewImportRowView[];
  total?: number;
  row_offset?: number;
  row_limit?: number;
};

export type OtaReviewImportCreateResponse = {
  job?: OtaReviewImportJobView;
  profile?: OtaReviewProfileView | null;
  preview?: Record<string, unknown>[];
  warnings?: string[];
};

/**
 * 预览响应里 `column_map` 的读口径。
 *
 * 与请求侧的 `OtaReviewImportColumnMap`（必填 `score_parser`/`content`）刻意分开：
 * 后端返回的是「最终采用的映射」，**未映射的可选字段会显式给 `null`** 而不是不出现，
 * `content` 在极端情况（如 profile 未识别但仍返回 200）也可能是 `null`。
 * 用请求类型去读响应会让严格模式下的类型与实际 JSON 不符。
 */
export type OtaReviewImportPreviewColumnMap = {
  score_parser?: ScoreParserId | null;
  content?: string | null;
  rating?: string | null;
  store?: string | null;
  city?: string | null;
  review_time?: string | null;
  reply?: string[] | null;
};

/**
 * `:import:preview` 的响应：**只有解析结果，没有 job**。
 *
 * `profile` 允许 `null`（未识别到注册表格式时后端仍返回表头与列数）；
 * `column_map` 是后端最终采用的映射（自动识别或请求里的 `column_map_json`），
 * 自动识别时值是从文件里反查到的**原表头**。
 */
export type OtaReviewImportPreviewResponse = {
  profile?: OtaReviewProfileView | null;
  headers?: string[];
  column_map?: OtaReviewImportPreviewColumnMap | null;
  total_rows?: number;
  skipped_rows?: number;
  warnings?: string[];
};

export type OtaReviewImportProfilesResponse = {
  version?: string;
  normalization?: string;
  profiles?: OtaReviewProfileView[];
};

export type OtaReviewSyncRequest = {
  job_id: string;
  url?: string | null;
  row_indices?: number[] | null;
};

/** 粘贴路径的溯源字段：全部可选，缺省由后端用 tagger 常量补齐。 */
export type OtaReviewInlineAnalysisMeta = {
  tagger_version?: string | null;
  catalog_version?: string | null;
  model_id?: string | null;
  model?: string | null;
};

export type OtaReviewSyncInlineRequest = {
  results: ReviewResult[];
  url?: string | null;
  analysis_meta?: OtaReviewInlineAnalysisMeta | null;
};

export type OtaReviewSyncRowView = {
  row_index: number;
  sync_status: string;
  sync_error?: string | null;
  idempotency_key?: string | null;
};

export type OtaReviewSyncResponse = {
  job_id: string;
  total?: number;
  synced?: number;
  failed?: number;
  skipped?: number;
  rows?: OtaReviewSyncRowView[];
};

/**
 * 上传 Excel 并同步建单。
 *
 * 解析在后端同步完成，响应当场带 `profile` / `preview`；`column_map_json`
 * 只在手工映射兜底时发送（请求级覆盖，不落租户配置）。
 */
export function importOtaReviewExcel(
  file: File,
  columnMap?: OtaReviewImportColumnMap,
  onProgress?: (percent: number, stage: UploadProgressStage) => void,
  signal?: AbortSignal,
): Promise<OtaReviewImportCreateResponse> {
  const fields = columnMap ? { column_map_json: JSON.stringify(columnMap) } : undefined;
  return api.uploadWithProgress<OtaReviewImportCreateResponse>(
    OTA_REVIEW_IMPORT_PATH,
    file,
    '',
    onProgress,
    signal,
    fields,
  );
}

/**
 * 上传 Excel 并**只预览解析结果**（不建单、不入队）。
 *
 * 与 `importOtaReviewExcel` 完全同构：同一个 `api.uploadWithProgress`，只换 path 与
 * 返回类型。两阶段导入的第一步——用户看完数字统计点「确认导入」才调 `:import`。
 * 错误码与 `:import` 一致，全部走 `X-Error-Code`。
 */
export function previewOtaReviewExcel(
  file: File,
  columnMap?: OtaReviewImportColumnMap,
  onProgress?: (percent: number, stage: UploadProgressStage) => void,
  signal?: AbortSignal,
): Promise<OtaReviewImportPreviewResponse> {
  const fields = columnMap ? { column_map_json: JSON.stringify(columnMap) } : undefined;
  return api.uploadWithProgress<OtaReviewImportPreviewResponse>(
    OTA_REVIEW_IMPORT_PREVIEW_PATH,
    file,
    '',
    onProgress,
    signal,
    fields,
  );
}

/** 任务列表：`status` 可选；`limit/offset` 默认 20/0。 */
export function fetchOtaReviewJobs(params: {
  status?: string;
  limit?: number;
  offset?: number;
} = {}): Promise<OtaReviewImportJobListResponse> {
  const query = new URLSearchParams();
  if (params.status) query.set('status', params.status);
  query.set('limit', String(params.limit ?? 20));
  query.set('offset', String(params.offset ?? 0));
  return api.get<OtaReviewImportJobListResponse>(`${OTA_REVIEW_JOBS_PATH}?${query.toString()}`);
}

/** 任务详情：默认取当前页 50 行；明细默认不下发 `source_fields_json`。 */
export function fetchOtaReviewJob(
  jobId: string,
  params: {
    row_offset?: number;
    row_limit?: number;
    analysis_status?: string;
    sync_status?: string;
    include_source?: boolean;
  } = {},
): Promise<OtaReviewImportJobDetailResponse> {
  const query = new URLSearchParams();
  query.set('row_offset', String(params.row_offset ?? 0));
  query.set('row_limit', String(params.row_limit ?? 50));
  if (params.analysis_status) query.set('analysis_status', params.analysis_status);
  if (params.sync_status) query.set('sync_status', params.sync_status);
  query.set('include_source', String(params.include_source === true));
  return api.get<OtaReviewImportJobDetailResponse>(
    `${OTA_REVIEW_JOBS_PATH}:${encodeURIComponent(jobId)}?${query.toString()}`,
  );
}

/** 重试失败行：成功行的 `analysis_json` 由后端保证字节不变。 */
export function retryOtaReviewJob(
  jobId: string,
  onlyFailed = true,
): Promise<OtaReviewImportJobView> {
  return api.post<OtaReviewImportJobView>(
    `${OTA_REVIEW_JOBS_PATH}:${encodeURIComponent(jobId)}:retry`,
    { only_failed: onlyFailed },
  );
}

/** 导入任务的 HEARTS 同步。 */
export function syncOtaReviewJob(body: OtaReviewSyncRequest): Promise<OtaReviewSyncResponse> {
  return api.post<OtaReviewSyncResponse>(OTA_REVIEW_SYNC_PATH, body);
}

/** 粘贴点评路径：无需 Excel/job_id，后端就地建内联任务后复用同一同步链路。 */
export function syncOtaReviewInline(
  body: OtaReviewSyncInlineRequest,
): Promise<OtaReviewSyncResponse> {
  return api.post<OtaReviewSyncResponse>(OTA_REVIEW_SYNC_INLINE_PATH, body);
}

/** 手工映射下拉的数据源（P1，识别失败才拉）。 */
export function fetchOtaReviewImportProfiles(): Promise<OtaReviewImportProfilesResponse> {
  return api.get<OtaReviewImportProfilesResponse>(OTA_REVIEW_IMPORT_PROFILES_PATH);
}

/** 通知接口：组件把 `notify` 适配成这个形状，文案仍由本文件给出。 */
export type OtaReviewSyncNotifier = {
  success: (message: string) => void;
  error: (message: string) => void;
};

/**
 * 两条同步路径共用的请求 + toast 逻辑。
 *
 * 调用方只负责「选哪个请求函数、body 里带什么」，toast 的三种结果文案在这里
 * 一份写完：未配置 / 成功 / 失败都取本文件的常量，杜绝组件各写一份走样。
 */
export async function runOtaReviewSync(
  call: () => Promise<OtaReviewSyncResponse>,
  notifier: OtaReviewSyncNotifier,
): Promise<OtaReviewSyncResponse | null> {
  try {
    const response = await call();
    if ((response.failed ?? 0) > 0) {
      notifier.error(heartsFailureMessage(`有 ${response.failed} 行同步失败`));
      return response;
    }
    notifier.success(HEARTS_SUCCESS_MESSAGE);
    return response;
  } catch (error: unknown) {
    const code = otaReviewErrorCode(error);
    if (code === OTA_IMPORT_ERROR_CODES.HEARTS_NOT_CONFIGURED) {
      notifier.error(HEARTS_NOT_CONFIGURED_MESSAGE);
      return null;
    }
    const reason =
      (error instanceof ApiError ? error.message : errorText(error)) ||
      HEARTS_FAILURE_FALLBACK_REASON;
    notifier.error(heartsFailureMessage(reason));
    return null;
  }
}