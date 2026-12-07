// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';
import type { EnterpriseAuthUser } from '@/auth';
import { AGENT_CATALOG } from '@/lib/agentCatalog';
import { notify } from '@/components/ui';
import {
  HEARTS_BUTTON_LABEL,
  HEARTS_NOT_CONFIGURED_MESSAGE,
  HEARTS_SUCCESS_MESSAGE,
  OTA_IMPORT_ERROR_CODES,
  OTA_REVIEW_MAX_CHARS,
  fetchOtaReviewCatalog,
  heartsFailureMessage,
  type OtaReviewSyncInlineRequest,
} from '@/api/otaReview';

import OtaReviewWorkspace, { CSV_COLUMNS, buildCsvText } from './OtaReviewWorkspace';

const user: EnterpriseAuthUser = {
  id: 'user-1',
  username: 'member',
  tenant_id: 'tenant_demo',
  role: 'member',
};

const entry = AGENT_CATALOG.find((row) => row.entry === 'ota-review')!;

//: 与后端 `OtaReviewApiAccessResponse` 逐字段对应（`feature_key` / `max_labels` / `model` 都有）。
const ACCESS = {
  feature_key: 'ota-review',
  required_scope: 'ota-review:run',
  endpoint_path: '/api/v1/ota-review',
  docs_path: '/api/v1/docs',
  public_base_url: 'https://staffdeck.example.com',
  catalog_version: '1203',
  content_sha1: 'sha1',
  max_batch: 200,
  max_chars: 1500,
  max_labels: 6,
  model_id: 'qwen-plus-ota',
  model: 'qwen-plus',
  warnings: [] as string[],
};

//: 后端 `:catalog` 下发的是**原始三级树**（`dimensions[].categories[].details[]`），
//: 不是拍平的 `tags`；前端 `fetchOtaReviewCatalog()` 负责拍平。
//: 下面的值全部从真实 `catalog_response()` 响应里裁剪（维度/分类/明细名、code 形态、
//: stats 数字都是真的），只把明细截成 2 条、keywords/examples 各截短，避免 fixture 臃肿。
const CATALOG = {
  catalog_version: '1203',
  content_sha1: 'e0dabd52cbc1e48b8a50d8b8b653f373602a4018',
  stats: {
    dimensions: 7,
    categories: 24,
    details: 54,
    polarity_positive: 27,
    polarity_negative: 27,
  },
  dimensions: [
    {
      dimension_code: 'D1',
      dimension: '菜品与口味',
      categories: [
        {
          category_code: 'D1-C1',
          category: '菜品种类',
          details: [
            {
              detail_code: 'T001',
              detail: '菜品种类丰富',
              polarity: '正向',
              keywords: ['种类丰富', '菜品丰富', '品种多'],
              examples: ['菜品种类丰富', '菜品丰富'],
            },
            {
              detail_code: 'T002',
              detail: '菜品种类单一',
              polarity: '负向',
              keywords: ['种类少', '品种少', '菜品少'],
              examples: ['只有白水锅，种类少，水果种类还行', '品种少，龙虾一人半只'],
            },
          ],
        },
      ],
    },
  ],
};

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    json: async () => body,
    text: async () => JSON.stringify(body ?? {}),
  } as unknown as Response;
}

type RunCall = { body: Record<string, unknown>; url: string };

/** 统一的 fetch 桩：按路径分发，记录 `:run` / 两条同步路径的请求体。 */
function installFetch(options: {
  run?: (body: Record<string, unknown>, signal?: AbortSignal) => Promise<Response> | Response;
  catalog?: () => Response;
  access?: () => Response;
  jobs?: () => Response;
  syncInline?: (body: Record<string, unknown>) => Response | Promise<Response>;
  syncJob?: (body: Record<string, unknown>) => Response | Promise<Response>;
} = {}) {
  const calls: RunCall[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes('ota-review:catalog')) {
      return options.catalog ? options.catalog() : jsonResponse(CATALOG);
    }
    if (url.includes('ota-review:api-access')) {
      return options.access ? options.access() : jsonResponse(ACCESS);
    }
    if (url.includes('ota-review:jobs')) {
      return options.jobs ? options.jobs() : jsonResponse({ items: [], total: 0 });
    }
    // `sync-inline` 必须先于 `sync` 判断，否则会被前缀分支截走
    if (url.includes('ota-review:sync-inline')) {
      const body = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
      calls.push({ body, url });
      return options.syncInline
        ? options.syncInline(body)
        : jsonResponse({ job_id: 'inline-1', total: 1, synced: 1, failed: 0, skipped: 0 });
    }
    if (url.includes('ota-review:sync')) {
      const body = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
      calls.push({ body, url });
      return options.syncJob
        ? options.syncJob(body)
        : jsonResponse({ job_id: 'job-1', total: 1, synced: 1, failed: 0, skipped: 0 });
    }
    if (url.includes('ota-review:run')) {
      const body = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>;
      calls.push({ body, url });
      if (options.run) return options.run(body, init?.signal ?? undefined);
      return jsonResponse({ ok: true, catalog_version: '1203', results: [], warnings: [] });
    }
    // AppHeader 等其它请求：给个空对象，不影响本页面
    return jsonResponse({});
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls, fetchMock };
}

function renderWorkspace() {
  return render(
    <I18nProvider>
      <MemoryRouter initialEntries={['/enterprise/agent-apps/ota-review']}>
        <OtaReviewWorkspace entry={entry} currentUser={user} />
      </MemoryRouter>
    </I18nProvider>,
  );
}

/** 一次性写满受控 textarea（逐字输入在 jsdom 里纯属浪费）。 */
function typeReviews(value: string) {
  const textarea = screen.getByLabelText('粘贴评价内容');
  fireEvent.change(textarea, { target: { value } });
  return textarea as HTMLTextAreaElement;
}

/**
 * jsdom 的 Blob 既没有 `.text()` 也没有 `.arrayBuffer()`，只能走 FileReader。
 *
 * 用 `readAsArrayBuffer` 而不是 `readAsText`：后者按规范会**吃掉 BOM**，
 * 而「CSV 带 BOM 才能被 Excel 正确识别为 UTF-8」正是要断言的行为。
 */
function readBlobBytes(blob: Blob): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(new Uint8Array(reader.result as ArrayBuffer));
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

beforeEach(() => {
  vi.unstubAllGlobals();
});

describe('OtaReviewWorkspace 外壳与空态', () => {
  it('沿用统一外壳：页标题 + 返回入口 + API 接入按钮，且没有模型选择器', async () => {
    installFetch();
    renderWorkspace();

    expect(await screen.findByText('Agent 广场 · OTA 渠道评价分析')).toBeTruthy();
    expect(screen.getByText('← 返回 Agent 广场')).toBeTruthy();
    expect(screen.getByRole('button', { name: /API 接入/ })).toBeTruthy();
    // 模型由服务端按功能统一配置：页面上不该出现模型下拉，也不展示模型说明
    expect(screen.queryByRole('button', { name: '选择模型' })).toBeNull();
    expect(screen.queryByText(/模型由平台按功能统一配置/)).toBeNull();
  });

  it('空态：未输入时按钮禁用，右栏给出引导文案', async () => {
    installFetch();
    renderWorkspace();

    const start = await screen.findByRole('button', { name: /开始分析/ });
    expect((start as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('粘贴评价后点开始分析')).toBeTruthy();
  });

  it('只按空行切分，且页面上没有切分方式切换控件', async () => {
    installFetch();
    renderWorkspace();

    // 单换行不分条：2 条（第一/第二条算一条，第三条独立）
    typeReviews('第一条\n第二条\n\n第三条');
    expect(await screen.findByText(/已识别 2 条/)).toBeTruthy();
    // 不应存在任何切分模式切换按钮
    expect(screen.queryByRole('button', { name: '按行' })).toBeNull();
    expect(screen.queryByRole('button', { name: '按空行' })).toBeNull();
  });

  it('超过单批上限时按钮置灰并提示分批', async () => {
    installFetch();
    renderWorkspace();

    typeReviews(Array.from({ length: 201 }, (_, index) => `评价${index}`).join('\n\n'));
    expect(await screen.findByText(/超过 200 条上限，请分批提交/)).toBeTruthy();
    expect((screen.getByRole('button', { name: /开始分析/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('OtaReviewWorkspace 分析与结果', () => {
  it('提交后逐条渲染极性、标签（维度-分类-明细）与理由', async () => {
    const { calls } = installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            {
              id: 'r1',
              text: '菜品很新鲜，服务员也热情，下次还来',
              polarity: '正向',
              truncated: false,
              reason: '明确夸赞菜品与服务，表达复购意愿',
              tags: [{ dimension: '菜品与口味', category: '食材新鲜度', detail: '食材新鲜', polarity: '正向' }],
            },
            {
              id: 'r2',
              text: '等了四十分钟才上菜，菜还是凉的',
              polarity: '负向',
              truncated: false,
              reason: '抱怨等待时间长且菜品温度不足',
              tags: [
                { dimension: '服务与运营', category: '服务响应', detail: '上菜慢', polarity: '负向' },
                { dimension: '菜品与口味', category: '口味与口感', detail: '菜品偏凉', polarity: '负向' },
              ],
            },
            {
              id: 'r3',
              text: '餐厅在二楼，晚上七点营业',
              polarity: '中性',
              truncated: false,
              reason: '仅陈述位置与营业时间',
              tags: [],
            },
          ],
        }),
    });
    renderWorkspace();

    typeReviews('菜品很新鲜，服务员也热情，下次还来\n\n等了四十分钟才上菜，菜还是凉的\n\n餐厅在二楼，晚上七点营业');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText('负向 1')).toBeTruthy();
    expect(screen.getByText('正向 1')).toBeTruthy();
    expect(screen.getByText('中性 1')).toBeTruthy();
    expect(screen.getByText('菜品与口味-食材新鲜度-食材新鲜')).toBeTruthy();
    expect(screen.getByText('服务与运营-服务响应-上菜慢')).toBeTruthy();
    expect(screen.getByText('2 个标签')).toBeTruthy();
    expect(screen.getByText(/理由：仅陈述位置与营业时间/)).toBeTruthy();
    // 中性条目不给空标签区，只给一句「无标签（中性）」
    expect(screen.getByText('无标签（中性）')).toBeTruthy();
    expect(screen.getAllByTestId('ota-result-card')).toHaveLength(3);

    // 请求体：没有 model_config_id；只有 id / text；max_tags 固定 6
    expect(calls).toHaveLength(1);
    expect(calls[0].body).not.toHaveProperty('model_config_id');
    expect(calls[0].body.max_tags).toBe(6);
    expect(calls[0].body.reviews).toEqual([
      { id: 'r1', text: '菜品很新鲜，服务员也热情，下次还来' },
      { id: 'r2', text: '等了四十分钟才上菜，菜还是凉的' },
      { id: 'r3', text: '餐厅在二楼，晚上七点营业' },
    ]);
  });

  it('占位符条目在前端就判中性、不进请求体，但结果里仍占一席', async () => {
    const { calls } = installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            {
              id: 'r2',
              text: '菜品很新鲜',
              polarity: '正向',
              tags: [],
              reason: '明确夸赞',
              truncated: false,
            },
          ],
        }),
    });
    renderWorkspace();

    typeReviews('-\n\n菜品很新鲜\n\n此用户未填写评价内容');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText('正向 1')).toBeTruthy();
    // 两条占位符直接中性
    expect(screen.getByText('中性 2')).toBeTruthy();
    expect(screen.getAllByText('未提交模型')).toHaveLength(2);
    expect(screen.getAllByTestId('ota-result-card')).toHaveLength(3);
    // 只提交了一条
    const reviews = calls[0].body.reviews as { id: string; text: string }[];
    expect(reviews).toHaveLength(1);
    expect(reviews[0]).toEqual({ id: 'r2', text: '菜品很新鲜' });
  });

  it('全中性时给出解释条，而不是让人以为打标失败', async () => {
    installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            { id: 'r1', text: '餐厅在二楼', polarity: '中性', tags: [], reason: '仅陈述事实', truncated: false },
          ],
        }),
    });
    renderWorkspace();

    typeReviews('餐厅在二楼');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText(/本批全部判为中性/)).toBeTruthy();
  });

  it('加载态：骨架卡 + 「分析中 n/N」，取消会真正中断请求', async () => {
    let capturedSignal: AbortSignal | undefined;
    installFetch({
      run: (_body, signal) => {
        capturedSignal = signal;
        return new Promise<Response>((_resolve, reject) => {
          signal?.addEventListener('abort', () => {
            const error = new Error('The operation was aborted.');
            error.name = 'AbortError';
            reject(error);
          });
        });
      },
    });
    renderWorkspace();

    typeReviews('第一条\n\n第二条\n\n第三条');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText(/分析中 0\/3/)).toBeTruthy();
    expect(screen.getAllByTestId('ota-skeleton').length).toBeGreaterThan(0);

    await userEvent.setup().click(screen.getByRole('button', { name: /取消/ }));
    await waitFor(() => expect(capturedSignal?.aborted).toBe(true));
    // 取消后回到空态（不是错误态），左侧输入保留
    expect(await screen.findByText('粘贴评价后点开始分析')).toBeTruthy();
    expect((screen.getByLabelText('粘贴评价内容') as HTMLTextAreaElement).value).toContain('第三条');
  });

  it('整批错误：右栏红 banner + 重试，左侧输入不清空', async () => {
    let attempt = 0;
    installFetch({
      run: async () => {
        attempt += 1;
        if (attempt === 1) {
          return jsonResponse({ code: 'FEATURE_MODEL_NOT_CONFIGURED', message: '模型未配置' }, 503);
        }
        return jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [{ id: 'r1', text: '第一条', polarity: '正向', tags: [], reason: '夸赞', truncated: false }],
        });
      },
    });
    renderWorkspace();

    typeReviews('第一条');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText(/该功能尚未配置模型/)).toBeTruthy();
    expect((screen.getByLabelText('粘贴评价内容') as HTMLTextAreaElement).value).toBe('第一条');

    await userEvent.setup().click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByText('正向 1')).toBeTruthy();
  });

  it('错误码走 X-Error-Code 响应头（与真实后端一致，body 只有 detail）', async () => {
    // 真实后端 `_ota_http_error()` 的响应体是 {detail}，稳定 code 只放在头里。
    // 若前端只读 body 就会拿不到 code，FEATURE_MODEL_NOT_CONFIGURED 这类翻译会失效。
    const headerResponse = (detail: string, status: number, code: string): Response =>
      ({
        ok: false,
        status,
        statusText: 'Error',
        headers: { get: (name: string) => (name.toLowerCase() === 'x-error-code' ? code : null) },
        json: async () => ({ detail }),
        text: async () => JSON.stringify({ detail }),
      }) as unknown as Response;

    let attempt = 0;
    installFetch({
      run: async () => {
        attempt += 1;
        if (attempt === 1) {
          return headerResponse('features.ota-review 未配置', 503, 'FEATURE_MODEL_NOT_CONFIGURED');
        }
        return jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [{ id: 'r1', text: '第一条', polarity: '正向', tags: [], reason: '夸赞' }],
        });
      },
    });
    renderWorkspace();

    typeReviews('第一条');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    // 翻译后的中文文案（而非后端原始 detail）
    expect(await screen.findByText(/该功能尚未配置模型/)).toBeTruthy();
    expect(screen.queryByText(/features.ota-review 未配置/)).toBeNull();
    // 左侧输入不动
    expect((screen.getByLabelText('粘贴评价内容') as HTMLTextAreaElement).value).toBe('第一条');
  });

  it('单条失败：红卡标失败并可只重试失败项（成功条目不被冲掉）', async () => {
    let attempt = 0;
    const bodies: Record<string, unknown>[] = [];
    installFetch({
      run: async (body) => {
        attempt += 1;
        bodies.push(body);
        const reviews = body.reviews as { id: string; text: string }[];
        if (attempt === 1) {
          return jsonResponse({
            ok: false,
            catalog_version: '1203',
            warnings: [],
            results: [
              { id: reviews[0].id, text: reviews[0].text, polarity: '正向', tags: [], reason: '夸赞', truncated: false },
              { id: reviews[1].id, text: reviews[1].text, polarity: null, tags: [], error: '上游超时', truncated: false },
            ],
          });
        }
        return jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            { id: reviews[0].id, text: reviews[0].text, polarity: '负向', tags: [], reason: '抱怨', truncated: false },
          ],
        });
      },
    });
    renderWorkspace();

    typeReviews('第一条\n\n第二条');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    expect(await screen.findByText('打标失败：上游超时')).toBeTruthy();
    expect(screen.getByText('正向 1')).toBeTruthy();

    await userEvent.setup().click(screen.getByRole('button', { name: /重试失败项/ }));
    await waitFor(() => expect(bodies).toHaveLength(2));
    // 第二次只带失败的那一条
    expect((bodies[1].reviews as { id: string }[]).map((row) => row.id)).toEqual(['r2']);
    await waitFor(() => expect(screen.getByText('负向 1')).toBeTruthy());
    // 第一条（原本正向）没被冲掉
    expect(screen.getByText('正向 1')).toBeTruthy();
    expect(screen.queryByText('打标失败：上游超时')).toBeNull();
  });

  it('超长文本：提交前黄字提示，结果卡带「已截断」角标', async () => {
    installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            { id: 'r1', text: '长文', polarity: '中性', tags: [], reason: '仅陈述', truncated: true },
          ],
        }),
    });
    renderWorkspace();

    typeReviews('a'.repeat(OTA_REVIEW_MAX_CHARS + 10));
    expect(await screen.findByText(/超出部分不参与分析/)).toBeTruthy();

    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    expect(await screen.findByText('已截断')).toBeTruthy();
  });

  it('标签库未就绪（409 CATALOG_NOT_READY）：黄条 + 按钮禁用', async () => {
    installFetch({
      catalog: () => jsonResponse({ code: 'CATALOG_NOT_READY', message: '标签库未就绪' }, 409),
    });
    renderWorkspace();

    expect(await screen.findByText(/标签库未加载/)).toBeTruthy();
    typeReviews('菜品很新鲜');
    expect((screen.getByRole('button', { name: /开始分析/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('回包里的 warnings 显示在结果区顶部（例如 catalog_version 不一致）', async () => {
    installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1204',
          warnings: ['请求标签库版本 1203 与服务端 1204 不一致'],
          results: [{ id: 'r1', text: '第一条', polarity: '中性', tags: [], reason: '仅陈述', truncated: false }],
        }),
    });
    renderWorkspace();

    typeReviews('第一条');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    expect(await screen.findByText(/请求标签库版本 1203 与服务端 1204 不一致/)).toBeTruthy();
    // 版本号跟着回包更新
    expect(screen.getByText('标签库 v1204')).toBeTruthy();
  });
});

describe('OtaReviewWorkspace 导出', () => {
  it('下载 CSV：列序固定 id,text,polarity,tags,reason，且带 BOM 供 Excel 直接打开', async () => {
    const createObjectURL = vi.fn((_blob: Blob) => 'blob:csv');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(window.URL, 'createObjectURL', { configurable: true, value: createObjectURL });
    Object.defineProperty(window.URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    let downloaded: Blob | null = null;
    createObjectURL.mockImplementation((_blob: Blob) => {
      downloaded = _blob;
      return 'blob:csv';
    });

    installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [
            {
              id: 'r1',
              text: '等了四十分钟才上菜',
              polarity: '负向',
              reason: '抱怨等待时间长',
              truncated: false,
              tags: [
                { dimension: '服务与运营', category: '服务响应', detail: '上菜慢', polarity: '负向' },
                { dimension: '菜品与口味', category: '口味与口感', detail: '菜品偏凉', polarity: '负向' },
              ],
            },
          ],
        }),
    });
    renderWorkspace();

    typeReviews('等了四十分钟才上菜');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    await screen.findByTestId('ota-result-card');

    await userEvent.setup().click(screen.getByRole('button', { name: /下载 CSV/ }));
    expect(click).toHaveBeenCalledTimes(1);
    expect(downloaded).not.toBeNull();

    // BOM 三字节：Excel 双击打开才不会把 UTF-8 当成本地编码
    const bytes = await readBlobBytes(downloaded as unknown as Blob);
    expect(Array.from(bytes.slice(0, 3))).toEqual([0xef, 0xbb, 0xbf]);
    // TextDecoder 会吃掉 BOM，所以按文本断言时先去一次（无论有没有都行）
    const text = new TextDecoder('utf-8').decode(bytes).replace(/^\ufeff/, '');
    const lines = text.trimEnd().split('\r\n');
    expect(lines[0]).toBe('id,text,polarity,tags,reason');
    expect(CSV_COLUMNS).toEqual(['id', 'text', 'polarity', 'tags', 'reason']);
    expect(lines[1]).toContain('r1');
    expect(lines[1]).toContain('负向');
    // 标签用分号拼接，避免和 CSV 的逗号分隔冲散列
    expect(lines[1]).toContain('服务与运营-服务响应-上菜慢;菜品与口味-口味与口感-菜品偏凉');
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
  });

  it('复制 JSON / 复制 CSV 走剪贴板', async () => {
    const user1 = userEvent.setup();
    // userEvent.setup() 会自己装一个 clipboard 桩，所以要先 setup 再覆盖
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });

    installFetch({
      run: async () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          warnings: [],
          results: [{ id: 'r1', text: '第一条', polarity: '中性', tags: [], reason: '仅陈述', truncated: false }],
        }),
    });
    renderWorkspace();

    typeReviews('第一条');
    await user1.click(screen.getByRole('button', { name: /开始分析/ }));
    await screen.findByTestId('ota-result-card');

    await user1.click(screen.getByRole('button', { name: /复制 JSON/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(String(writeText.mock.calls[0][0])).toContain('"polarity": "中性"');

    await user1.click(screen.getByRole('button', { name: /复制 CSV/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(2));
    expect(String(writeText.mock.calls[1][0])).toContain('id,text,polarity,tags,reason');
  });

  it('buildCsvText 对含逗号/引号/换行的文本做 RFC4180 转义', () => {
    const csv = buildCsvText([
      {
        id: 'r1',
        text: '菜一般，"还行"，\n下次不会来',
        polarity: '中性',
        tags: [],
        reason: '含逗号, 和引号"',
        truncated: false,
        lowConfidence: false,
        error: '',
        origin: 'model',
      },
    ]);
    const body = csv.replace(/^\ufeff/, '');
    expect(body).toContain('"菜一般，""还行""，\n下次不会来"');
    expect(body).toContain('"含逗号, 和引号"""');
  });

  it('low_confidence 只加角标，不改变极性结论', async () => {
    const { calls } = installFetch({
      run: () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          results: [
            {
              id: 'r1',
              text: '菜还行吧',
              polarity: '中性',
              tags: [],
              reason: '表述模糊',
              low_confidence: true,
            },
          ],
          warnings: [],
        }),
    });
    renderWorkspace();

    typeReviews('菜还行吧');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    const card = await screen.findByTestId('ota-result-card');
    // 极性仍是中性（不因置信度低改成别的值）
    expect(card.textContent).toContain('中性');
    expect(card.textContent).toContain('置信度偏低');
    expect(calls).toHaveLength(1);
  });

  it('max_tags 取自 :api-access 的 max_labels，而不是写死 6', async () => {
    const { calls } = installFetch({
      access: () =>
        jsonResponse({
          ...ACCESS,
          max_labels: 4,
          model: 'qwen-max',
        }),
      run: () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          results: [{ id: 'r1', text: '菜品很新鲜', polarity: '正向', tags: [], reason: '夸赞' }],
          warnings: [],
        }),
    });
    renderWorkspace();

    // 服务端把上限收紧到 4，页面文案与请求体都要跟着走
    expect(await screen.findByText(/标签最多 4 个/)).toBeTruthy();
    typeReviews('菜品很新鲜');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].body.max_tags).toBe(4);
  });

  it(':catalog 的原始三级树能被拍平（fetchOtaReviewCatalog 归一化）', async () => {
    installFetch({
      run: () =>
        jsonResponse({
          ok: true,
          catalog_version: '1203',
          results: [{ id: 'r1', text: '菜品很新鲜', polarity: '正向', tags: [], reason: '' }],
          warnings: [],
        }),
    });

    const catalog = await fetchOtaReviewCatalog();
    expect(catalog.catalog_version).toBe('1203');
    expect(catalog.tags).toHaveLength(2);
    expect(catalog.tags[0]).toMatchObject({
      dimension_code: 'D1',
      dimension: '菜品与口味',
      category_code: 'D1-C1',
      category: '菜品种类',
      detail_code: 'T001',
      detail: '菜品种类丰富',
      polarity: '正向',
      keywords: ['种类丰富', '菜品丰富', '品种多'],
    });
    // 拍平后不再嵌套 categories / details
    expect(catalog.tags[0]).not.toHaveProperty('categories');
    expect(catalog.tags[0]).not.toHaveProperty('details');
    // code 形态与 docs/open-api-v1.md 一致：D1 / D1-C1 / T001
    expect(catalog.tags[0].dimension_code).toMatch(/^D\d+$/);
    expect(catalog.tags[0].category_code).toMatch(/^D\d+-C\d+$/);
    expect(catalog.tags[0].detail_code).toMatch(/^T\d{3}$/);
    // `dimensions` 原样保留，供需要树形结构的调用方使用
    expect(catalog.dimensions).toHaveLength(1);
    expect(catalog.stats.details).toBe(54);
  });
});

const RUN_RESULT = {
  ok: true,
  catalog_version: '1203',
  warnings: [],
  model: { model_id: 'qwen-plus-ota', model: 'qwen-plus-ota' },
  results: [
    {
      id: 'r1',
      text: '菜品很新鲜',
      polarity: '正向',
      tags: [{ dimension: '菜品与口味', category: '食材新鲜度', detail: '食材新鲜', polarity: '正向' }],
      reason: '明确夸赞',
      truncated: false,
    },
  ],
};

async function runOneReview() {
  installFetch({ run: () => jsonResponse(RUN_RESULT) });
  renderWorkspace();
  typeReviews('菜品很新鲜');
  await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
  await screen.findByTestId('ota-result-card');
}

describe('OtaReviewWorkspace Excel 导入编排与 HEARTS 同步', () => {
  it('顶部两个入口 + tab 编排：切到导入任务再回来，v1 左输入/右结果不变', async () => {
    await runOneReview();
    const textarea = screen.getByLabelText('粘贴评价内容') as HTMLTextAreaElement;
    expect(textarea.value).toBe('菜品很新鲜');

    expect(screen.getByRole('button', { name: '导入 Excel' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '导入任务' }));
    expect(await screen.findByText('暂无导入任务')).toBeTruthy();
    // 任务 tab 不展示粘贴输入，也不展示原表列
    expect(screen.queryByLabelText('粘贴评价内容')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '粘贴点评' }));
    expect((screen.getByLabelText('粘贴评价内容') as HTMLTextAreaElement).value).toBe('菜品很新鲜');
    expect(screen.getAllByTestId('ota-result-card')).toHaveLength(1);
    expect(screen.getByText('菜品与口味-食材新鲜度-食材新鲜')).toBeTruthy();
  });

  it('结果区同步：粘贴路径走 sync-inline，与 Excel 路径共用 handler 和逐字文案', async () => {
    const ok = vi.spyOn(notify, 'success');
    const inlineBody: Record<string, unknown>[] = [];
    installFetch({
      run: () => jsonResponse(RUN_RESULT),
      syncInline: (body) => {
        inlineBody.push(body);
        return jsonResponse({ job_id: 'inline-1', total: 1, synced: 1, failed: 0, skipped: 0 });
      },
    });
    renderWorkspace();
    typeReviews('菜品很新鲜');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    await screen.findByTestId('ota-result-card');

    const syncButton = screen.getByTestId('ota-hearts-sync');
    expect(syncButton.textContent).toBe(HEARTS_BUTTON_LABEL);
    await userEvent.setup().click(syncButton);

    await waitFor(() => expect(ok).toHaveBeenCalledWith(HEARTS_SUCCESS_MESSAGE));
    expect(inlineBody).toHaveLength(1);
    const request = inlineBody[0] as unknown as OtaReviewSyncInlineRequest;
    expect(request.results).toHaveLength(1);
    expect(request.results[0]).toMatchObject({ polarity: '正向', text: '菜品很新鲜' });
    expect(request.analysis_meta).toMatchObject({
      catalog_version: '1203',
      model_id: 'qwen-plus-ota',
      model: 'qwen-plus-ota',
    });
  });

  it('Excel 路径的任务列表同步按钮走 :sync，成功文案与粘贴路径一致', async () => {
    const ok = vi.spyOn(notify, 'success');
    const syncBody: Record<string, unknown>[] = [];
    installFetch({
      jobs: () =>
        jsonResponse({
          items: [
            {
              id: 'job-1',
              filename: '美团.xlsx',
              status: 'succeeded',
              stage: 'done',
              progress: 1,
              total_rows: 1,
              succeeded_rows: 1,
              failed_rows: 0,
            },
          ],
          total: 1,
        }),
      syncJob: (body) => {
        syncBody.push(body);
        return jsonResponse({ job_id: 'job-1', total: 1, synced: 1, failed: 0, skipped: 0 });
      },
    });
    renderWorkspace();
    fireEvent.click(screen.getByRole('button', { name: '导入任务' }));
    expect(await screen.findByText('美团.xlsx')).toBeTruthy();

    await userEvent.setup().click(screen.getByRole('button', { name: HEARTS_BUTTON_LABEL }));
    await waitFor(() => expect(ok).toHaveBeenCalledWith(HEARTS_SUCCESS_MESSAGE));
    expect(syncBody).toEqual([{ job_id: 'job-1', row_indices: null }]);
  });

  it('未配置（X-Error-Code）与部分失败分别显示定死的两条文案', async () => {
    const error = vi.spyOn(notify, 'error');
    const headerResponse = (detail: string, status: number, code: string): Response =>
      ({
        ok: false,
        status,
        statusText: 'Error',
        headers: { get: (name: string) => (name.toLowerCase() === 'x-error-code' ? code : null) },
        json: async () => ({ detail }),
        text: async () => JSON.stringify({ detail }),
      }) as unknown as Response;

    installFetch({
      run: () => jsonResponse(RUN_RESULT),
      syncInline: () =>
        headerResponse('未配置', 503, OTA_IMPORT_ERROR_CODES.HEARTS_NOT_CONFIGURED),
    });
    renderWorkspace();
    typeReviews('菜品很新鲜');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    await screen.findByTestId('ota-result-card');
    await userEvent.setup().click(screen.getByTestId('ota-hearts-sync'));
    await waitFor(() => expect(error).toHaveBeenCalledWith(HEARTS_NOT_CONFIGURED_MESSAGE));

    error.mockClear();
    cleanup();
    installFetch({
      run: () => jsonResponse(RUN_RESULT),
      syncInline: () => jsonResponse({ job_id: 'inline-1', total: 3, synced: 1, failed: 2 }),
    });
    renderWorkspace();
    typeReviews('菜品很新鲜');
    await userEvent.setup().click(screen.getByRole('button', { name: /开始分析/ }));
    await screen.findByTestId('ota-result-card');
    await userEvent.setup().click(screen.getByTestId('ota-hearts-sync'));
    await waitFor(() => expect(error).toHaveBeenCalledWith(heartsFailureMessage('有 2 行同步失败')));
  });

  it('切 tab 离开任务列表后不再发轮询请求', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    let jobsCalls = 0;
    installFetch({
      jobs: () => {
        jobsCalls += 1;
        return jsonResponse({
          items: [{ id: 'job-run', filename: '抖音.xlsx', status: 'running', stage: 'analyzing', progress: 0.5 }],
          total: 1,
        });
      },
    });
    renderWorkspace();
    fireEvent.click(screen.getByRole('button', { name: '导入任务' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(jobsCalls).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(jobsCalls).toBe(2);

    fireEvent.click(screen.getByRole('button', { name: '粘贴点评' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15000);
    });
    expect(jobsCalls).toBe(2);
  });
});