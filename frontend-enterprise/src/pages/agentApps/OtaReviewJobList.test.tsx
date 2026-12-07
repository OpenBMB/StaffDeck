// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';

import OtaReviewJobList from './OtaReviewJobList';

const RUNNING = {
  items: [
    {
      id: 'job-run',
      filename: '抖音点评导出.xlsx',
      status: 'running',
      stage: 'analyzing',
      progress: 0.8,
      total_rows: 164,
      succeeded_rows: 132,
      failed_rows: 0,
      elapsed_ms: 12400,
      total_tokens: 1234,
    },
  ],
  total: 1,
  totals: { jobs: 1, prompt_tokens: 1000, completion_tokens: 234, total_tokens: 1234 },
};

const DONE = {
  items: [
    {
      id: 'job-run',
      filename: '抖音点评导出.xlsx',
      status: 'succeeded',
      stage: 'done',
      progress: 1,
      total_rows: 164,
      succeeded_rows: 164,
      failed_rows: 0,
      sync_status: 'none',
      elapsed_ms: 12500,
      total_tokens: 1234,
    },
  ],
  total: 1,
  totals: { jobs: 1, prompt_tokens: 1000, completion_tokens: 234, total_tokens: 1234 },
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

function setVisibility(value: string) {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value });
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

function renderList(props: Partial<ComponentProps<typeof OtaReviewJobList>> = {}) {
  return render(
    <I18nProvider>
      <OtaReviewJobList
        onOpenJob={vi.fn()}
        onSync={vi.fn()}
        {...props}
      />
    </I18nProvider>,
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  setVisibility('visible');
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('OtaReviewJobList', () => {
  it('渲染任务摘要，状态筛选/详情/同步入口可用', async () => {
    const onOpenJob = vi.fn();
    const onSync = vi.fn();
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => jsonResponse(DONE));
    vi.stubGlobal('fetch', fetchMock);
    renderList({ onOpenJob, onSync });
    await flush();

    expect(screen.getAllByTestId('ota-import-job-row')).toHaveLength(1);
    expect(screen.getByText('抖音点评导出.xlsx')).toBeTruthy();
    expect(screen.getByText('164/164 行')).toBeTruthy();
    expect(document.body.textContent).toContain('100%');
    // 顶部累计：1,234 token -> 1.23K；输入/输出分开显示
    expect(screen.getByTestId('ota-job-token-totals').textContent).toContain('1.23K');
    expect(screen.getByTestId('ota-job-token-totals').textContent).toContain('全部任务 1 个');
    expect(screen.getByTestId('ota-job-token-totals').textContent).toContain('输入 1.00K · 输出 234');
    // 每条任务展示耗时与 token
    expect(screen.getByText(/耗时：12\.5s/)).toBeTruthy();
    expect(screen.getByText(/Token：1\.23K/)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
    expect(onOpenJob).toHaveBeenCalledWith('job-run');
    fireEvent.click(screen.getByRole('button', { name: '同步至 HEARTS 系统' }));
    expect(onSync).toHaveBeenCalledWith('job-run');

    fireEvent.click(screen.getByRole('button', { name: 'succeeded' }));
    await flush();
    const lastCall = fetchMock.mock.calls[fetchMock.mock.calls.length - 1];
    expect(String(lastCall?.[0])).toContain('status=succeeded');
  });

  it('有 queued/running 时每 5s 轮询，终态后再拉一次即停止', async () => {
    const queue = [RUNNING, DONE, DONE, DONE];
    let index = 0;
    const fetchMock = vi.fn(async () => jsonResponse(queue[Math.min(index++, queue.length - 1)]));
    vi.stubGlobal('fetch', fetchMock);
    renderList();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await advance(5000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText('succeeded').length).toBeGreaterThan(0);

    // 终态补拉一次（由 hook 立即发起）
    await advance(5000);
    expect(fetchMock).toHaveBeenCalledTimes(3);

    await advance(15000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('建单成功后 refreshToken 变化：立即重拉，并把状态筛选复位到全部', async () => {
    const EMPTY = { items: [], total: 0 };
    const CREATED = {
      items: [
        {
          id: 'job-new',
          filename: '美团-大众点评导出.xlsx',
          status: 'queued',
          stage: 'queued',
          progress: 0,
          total_rows: 78,
          succeeded_rows: 0,
          failed_rows: 0,
        },
      ],
      total: 1,
    };
    // 带 status 筛选的请求返回空（模拟「用户停在失败筛选上」），只有不带 status 的
    // 请求才看得到新任务——这样「新任务出现」本身就证明筛选被复位了。
    // `created` 之前一律返回空列表，模拟「建单前列表里什么都没有」。
    let created = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (!created) return jsonResponse(EMPTY);
      return jsonResponse(String(input).includes('status=') ? EMPTY : CREATED);
    });
    vi.stubGlobal('fetch', fetchMock);

    const ui = (token: number) => (
      <I18nProvider>
        <OtaReviewJobList refreshToken={token} onOpenJob={vi.fn()} onSync={vi.fn()} />
      </I18nProvider>
    );

    const { rerender } = render(ui(0));
    await flush();
    expect(screen.queryAllByTestId('ota-import-job-row')).toHaveLength(0);

    // 用户停在「失败」筛选上：新建的 queued 任务本来就会被它挡住
    fireEvent.click(screen.getByRole('button', { name: 'failed' }));
    await flush();

    // 导入建单成功 → 工作台把令牌 +1
    created = true;
    fetchMock.mockClear();
    rerender(ui(1));
    await flush();
    await flush();

    // 新任务出现，不需要手动刷新页面
    expect(screen.getAllByTestId('ota-import-job-row')).toHaveLength(1);
    expect(screen.getByText('美团-大众点评导出.xlsx')).toBeTruthy();
    // 且确实发了一次不带筛选的请求（说明筛选已复位到全部）
    expect(fetchMock.mock.calls.map((call) => String(call[0])).some((url) => !url.includes('status='))).toBe(true);
  });

  it('页面隐藏暂停、恢复可见立即拉取；卸载后不再请求', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(RUNNING));
    vi.stubGlobal('fetch', fetchMock);
    const { unmount } = renderList();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    setVisibility('hidden');
    await advance(15000);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    setVisibility('visible');
    fireEvent(document, new Event('visibilitychange'));
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    unmount();
    await advance(15000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});


describe('OtaReviewJobList 分页', () => {
  function job(index: number) {
    return {
      id: `job-${index}`,
      filename: `第${index}个任务.xlsx`,
      status: 'succeeded',
      stage: 'done',
      progress: 1,
      total_rows: 10,
      succeeded_rows: 10,
      failed_rows: 0,
      elapsed_ms: 2200,
      total_tokens: 2000,
    };
  }

  it('每页 10 条；翻页请求 offset，页码与边界按钮正确，切筛选回第 1 页', async () => {
    const page1 = {
      items: Array.from({ length: 10 }, (_unused, index) => job(index)),
      total: 12,
      totals: { jobs: 12, prompt_tokens: 20000, completion_tokens: 4000, total_tokens: 24000 },
    };
    const page2 = {
      items: [job(10), job(11)],
      total: 12,
      totals: page1.totals,
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('status=failed')) return jsonResponse({ items: [], total: 0, totals: page1.totals });
      return jsonResponse(url.includes('offset=10') ? page2 : page1);
    });
    vi.stubGlobal('fetch', fetchMock);
    renderList();
    await flush();

    expect(screen.getAllByTestId('ota-import-job-row')).toHaveLength(10);
    expect(screen.getByText('第 1 / 2 页 · 共 12 个任务')).toBeTruthy();
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('limit=10');
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('offset=0');
    expect((screen.getByRole('button', { name: '上一页' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await flush();

    expect(screen.getAllByTestId('ota-import-job-row')).toHaveLength(2);
    expect(screen.getByText('第 2 / 2 页 · 共 12 个任务')).toBeTruthy();
    const lastUrl = String(fetchMock.mock.calls[fetchMock.mock.calls.length - 1]?.[0]);
    expect(lastUrl).toContain('offset=10');
    expect((screen.getByRole('button', { name: '下一页' }) as HTMLButtonElement).disabled).toBe(true);

    // 切状态筛选必须回到第 1 页重新拉，否则会停在 offset=10 看到空列表
    fireEvent.click(screen.getByRole('button', { name: 'failed' }));
    await flush();
    const filteredUrl = String(fetchMock.mock.calls[fetchMock.mock.calls.length - 1]?.[0]);
    expect(filteredUrl).toContain('status=failed');
    expect(filteredUrl).toContain('offset=0');
    expect(screen.getByText('第 1 / 1 页 · 共 0 个任务')).toBeTruthy();
  });
});
