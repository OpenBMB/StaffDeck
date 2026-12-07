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
    },
  ],
  total: 1,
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
    },
  ],
  total: 1,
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
