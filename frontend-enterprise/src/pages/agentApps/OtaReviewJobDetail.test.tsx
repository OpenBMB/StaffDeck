// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import type { ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';

import OtaReviewJobDetail from './OtaReviewJobDetail';

const JOB_RUNNING = {
  id: 'job-1',
  filename: '抖音点评导出.xlsx',
  status: 'running',
  stage: 'analyzing',
  progress: 0.5,
  total_rows: 2,
  succeeded_rows: 1,
  failed_rows: 1,
  metadata_json: { profile_name: '抖音点评' },
};

const JOB_DONE = { ...JOB_RUNNING, status: 'succeeded', stage: 'done', progress: 1 };

const DETAIL_RUNNING = {
  job: JOB_RUNNING,
  total: 2,
  row_offset: 0,
  row_limit: 50,
  rows: [
    {
      row_index: 1,
      excel_row: 2,
      content: '味道很好，服务也到位',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '正向', reason: '夸赞', tags: [] },
      sync_status: 'none',
      source_fields_json: { 文本内容: '味道很好，服务也到位', 图片内容: 'https://example.com/x' },
    },
    {
      row_index: 2,
      excel_row: 3,
      content: '等位太久，评分格式异常',
      analysis_status: 'failed',
      analysis_json: { error: '评分格式异常' },
      sync_status: 'none',
    },
  ],
};

const DETAIL_DONE = { ...DETAIL_RUNNING, job: JOB_DONE };

/**
 * 标签列样本：2 枚正向 / 1 枚负向 / 无标签各一行。
 *
 * 标签元素形状对齐后端 `tag.model_dump()`：`{dimension, category, detail, polarity}`，
 * **没有 `reason`**（理由在行级 `analysis_json.reason`）。
 */
const DETAIL_TAGS = {
  job: JOB_DONE,
  total: 3,
  row_offset: 0,
  row_limit: 50,
  rows: [
    {
      row_index: 1,
      excel_row: 2,
      content: '服务态度很好，环境也干净',
      analysis_status: 'succeeded',
      analysis_json: {
        polarity: '正向',
        reason: '明确夸赞服务与环境',
        tags: [
          { dimension: '产品', category: '服务', detail: '态度友好', polarity: '正向' },
          { dimension: '环境', category: '卫生', detail: '地面干净', polarity: '正向' },
        ],
      },
      sync_status: 'none',
    },
    {
      row_index: 2,
      excel_row: 3,
      content: '等位太久',
      analysis_status: 'succeeded',
      analysis_json: {
        polarity: '负向',
        reason: '抱怨等待时间',
        tags: [{ dimension: '流程', category: '等位', detail: '等候过久', polarity: '负向' }],
      },
      sync_status: 'none',
    },
    {
      row_index: 3,
      excel_row: 4,
      content: '今天天气不错',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '中性', reason: '与门店体验无关', tags: [] },
      sync_status: 'none',
    },
  ],
};

/** 脏值样本：`tags` 不是数组 / 元素不是对象 / 三级字段都不是字符串。 */
const DETAIL_TAGS_DIRTY = {
  job: JOB_DONE,
  total: 3,
  row_offset: 0,
  row_limit: 50,
  rows: [
    {
      row_index: 1,
      excel_row: 2,
      content: 'tags 不是数组',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '正向', tags: 'not-an-array' },
      sync_status: 'none',
    },
    {
      row_index: 2,
      excel_row: 3,
      content: '数组元素是 null 或字段全非字符串',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '正向', tags: [null, { dimension: 1, category: 2, detail: 3 }] },
      sync_status: 'none',
    },
    {
      row_index: 3,
      excel_row: 4,
      content: '标签字段缺省但有一项合法',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '负向', tags: [{ detail: '只有明细项', polarity: '负向' }] },
      sync_status: 'none',
    },
  ],
};

/** 三种同步状态各一行：用于验证 ✅ / ❌ 标记与 `none` / `failed` 的 title 区分。 */
const DETAIL_SYNC = {
  job: { ...JOB_DONE, sync_status: 'synced', synced_rows: 1 },
  total: 3,
  row_offset: 0,
  row_limit: 50,
  rows: [
    {
      row_index: 1,
      excel_row: 2,
      content: '已同步的那一行',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '正向' },
      sync_status: 'synced',
    },
    {
      row_index: 2,
      excel_row: 3,
      content: '同步失败的那一行',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '负向' },
      sync_status: 'failed',
    },
    {
      row_index: 3,
      excel_row: 4,
      content: '还没同步的那一行',
      analysis_status: 'succeeded',
      analysis_json: { polarity: '中性' },
      sync_status: 'none',
    },
  ],
};

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    headers: { get: () => null },
    json: async () => body,
    text: async () => JSON.stringify(body ?? {}),
  } as unknown as Response;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function renderDetail(props: Partial<ComponentProps<typeof OtaReviewJobDetail>> = {}) {
  return render(
    <I18nProvider>
      <OtaReviewJobDetail
        jobId="job-1"
        onBack={vi.fn()}
        onSync={vi.fn()}
        {...props}
      />
    </I18nProvider>,
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('OtaReviewJobDetail', () => {
  it('只展示点评内容与结果状态，不把原表 13/20 列铺到页面', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(DETAIL_RUNNING)));
    renderDetail();
    await flush();

    expect(screen.getAllByTestId('ota-import-job-row')).toHaveLength(2);
    expect(screen.getByText('味道很好，服务也到位')).toBeTruthy();
    expect(screen.getByText('评分格式异常')).toBeTruthy();
    expect(screen.getByText('正向')).toBeTruthy();
    expect(screen.getByText(/识别格式：抖音点评/)).toBeTruthy();
    expect(document.body.textContent).not.toContain('图片内容');
    expect(document.body.textContent).not.toContain('https://example.com/x');
    // 同步状态不再裸渲染英文枚举（这两行都是 sync_status: 'none'）
    expect(screen.getAllByTestId('ota-import-row-sync-mark').map((node) => node.textContent)).toEqual(['❌', '❌']);
    expect(screen.getAllByTestId('ota-import-row-sync-mark')[0].getAttribute('title')).toBe('未同步');
    expect(document.body.textContent).not.toContain('none');
  });

  it('同步状态用 ✅ / ❌ 标记展示，none 与 failed 靠 title 区分且补同步按钮只出现在失败行', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(DETAIL_SYNC)));
    renderDetail();
    await flush();

    // 任务头部：synced → ✅，title 带含义
    const jobMark = screen.getByTestId('ota-job-sync-mark');
    expect(jobMark.textContent).toBe('✅');
    expect(jobMark.getAttribute('title')).toBe('已同步');

    // 行明细：synced ✅ / failed ❌ / none ❌ —— 后两者颜色与 title 不同
    const rowMarks = screen.getAllByTestId('ota-import-row-sync-mark');
    expect(rowMarks.map((node) => node.textContent)).toEqual(['✅', '❌', '❌']);
    expect(rowMarks.map((node) => node.getAttribute('title'))).toEqual(['已同步', '同步失败', '未同步']);

    // 「补同步」只在 failed 行出现
    expect(screen.getAllByRole('button', { name: '补同步' })).toHaveLength(1);
    expect(screen.getAllByTestId('ota-import-job-row')[1].textContent).toContain('补同步');
    expect(screen.getAllByTestId('ota-import-job-row')[0].textContent).not.toContain('补同步');

    // 页面文本里不再出现裸枚举（注意 'succeeded' 是任务状态徽标，不等于 'synced'）
    expect(document.body.textContent).not.toContain('synced');
    expect(document.body.textContent).not.toContain('failed');
    expect(document.body.textContent).not.toContain('none');
  });

  it('标签列渲染匹配出的标签，无标签显示 —，且脏值不崩页面', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(DETAIL_TAGS)));
    renderDetail();
    await flush();

    // 表头新增了标签列
    expect(screen.getByRole('columnheader', { name: '标签' })).toBeTruthy();

    // 第 1 行两枚正向标签，层级用 '-' 连接（与 formatTag 口径一致）
    const firstRowTags = within(screen.getAllByTestId('ota-import-job-row')[0]).getAllByTestId('ota-import-row-tag');
    expect(firstRowTags.map((node) => node.textContent)).toEqual(['产品-服务-态度友好', '环境-卫生-地面干净']);
    // title 带极性，便于悬停看全
    expect(firstRowTags[0].getAttribute('title')).toBe('产品-服务-态度友好（正向）');
    // 配色来自共用模块，不是调用处临时写的
    expect(firstRowTags[0].className).toContain('text-[#1a7f4b]');

    // 第 2 行一枚负向标签：颜色必须与正向不同
    const secondRowTags = within(screen.getAllByTestId('ota-import-job-row')[1]).getAllByTestId('ota-import-row-tag');
    expect(secondRowTags.map((node) => node.textContent)).toEqual(['流程-等位-等候过久']);
    expect(secondRowTags[0].className).toContain('text-[#c0392b]');
    expect(secondRowTags[0].className).not.toContain('text-[#1a7f4b]');

    // 第 3 行 tags: [] → 灰色破折号，不留空白单元格
    const thirdRowCell = within(screen.getAllByTestId('ota-import-job-row')[2]).getByTestId('ota-import-row-tags');
    expect(thirdRowCell.textContent).toBe('—');

    // 结果列的极性文字挂了判定理由（只是 title，不新增可见行）
    expect(screen.getByTitle('明确夸赞服务与环境').textContent).toBe('正向');

    // 反向断言：类型守卫写坏时的典型症状
    expect(document.body.textContent).not.toContain('undefined');
    expect(document.body.textContent).not.toContain('[object Object]');
    expect(document.body.textContent).not.toContain('NaN');

    cleanup();

    // 脏值：tags 非数组 / 元素为 null / 三级字段非字符串 —— 一律降级成 —
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(DETAIL_TAGS_DIRTY)));
    renderDetail();
    await flush();

    const dirtyRows = screen.getAllByTestId('ota-import-job-row');
    expect(within(dirtyRows[0]).getByTestId('ota-import-row-tags').textContent).toBe('—');
    expect(within(dirtyRows[1]).getByTestId('ota-import-row-tags').textContent).toBe('—');
    // 只有 detail 一项合法时仍能展示（dimension/category 由 formatTag 的 filter 自然降级）
    const partialTags = within(dirtyRows[2]).getAllByTestId('ota-import-row-tag');
    expect(partialTags.map((node) => node.textContent)).toEqual(['只有明细项']);
    expect(document.body.textContent).not.toContain('undefined');
    expect(document.body.textContent).not.toContain('[object Object]');
  });

  it('每 2s 轮询，终态后再拉一次停止；请求不重叠', async () => {
    const queue = [DETAIL_RUNNING, DETAIL_DONE, DETAIL_DONE, DETAIL_DONE];
    let index = 0;
    const fetchMock = vi.fn(async () => jsonResponse(queue[Math.min(index++, queue.length - 1)]));
    vi.stubGlobal('fetch', fetchMock);
    renderDetail();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await advance(2000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getByText('succeeded')).toBeTruthy();

    await advance(2000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    await advance(10000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('重试失败行调用 retry 接口并恢复轮询；同步按钮共用同一个 handler', async () => {
    const retryFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes(':retry')) {
        expect(JSON.parse(String(init?.body || '{}'))).toEqual({ only_failed: true });
        return jsonResponse(JOB_RUNNING);
      }
      return jsonResponse(DETAIL_DONE);
    });
    vi.stubGlobal('fetch', retryFetch);
    const onBack = vi.fn();
    const onSync = vi.fn();
    renderDetail({ onBack, onSync });
    await flush();

    fireEvent.click(screen.getByRole('button', { name: /重试失败行/ }));
    await flush();
    expect(retryFetch.mock.calls.some((call) => String(call[0]).includes(':retry'))).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: '同步至 HEARTS 系统' }));
    expect(onSync).toHaveBeenCalledWith('job-1');

    fireEvent.click(screen.getByRole('button', { name: '返回任务列表' }));
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
