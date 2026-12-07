// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, api } from '@/api/client';
import {
  OTA_IMPORT_ERROR_CODES,
  fetchOtaReviewJobs,
  type OtaReviewImportCreateResponse,
  type OtaReviewProfileView,
} from '@/api/otaReview';
import { I18nProvider } from '@/i18n';

import OtaReviewImportDialog from './OtaReviewImportDialog';

const JOB = {
  id: 'job-1',
  filename: '美团-大众点评导出.xlsx',
  status: 'queued',
  stage: 'queued',
  total_rows: 79,
  metadata_json: {
    column_map: { score_parser: 'float_0_5', content: '评价', rating: '评分' },
    skipped_rows: 3,
  },
};

const PROFILE: OtaReviewProfileView = {
  id: 'meituan-dianping-v1',
  name: '美团-大众点评',
  channel: '美团',
  score_parser: 'float_0_5',
  required_headers: ['文本内容', '推荐等级', '门店名称'],
  optional_headers: ['门店所在城市', '评价时间'],
  semantic_fields: {
    content: { headers: ['评价'] },
    rating: { headers: ['评分'] },
  },
};

const CREATE: OtaReviewImportCreateResponse = {
  job: JOB,
  profile: PROFILE,
  preview: Array.from({ length: 7 }, (_, index) => ({
    评价: `第 ${index + 1} 条点评内容`,
    评分: index % 5 + 1,
    门店名称: '不应出现在页面上的原表列',
    图片内容: 'https://example.com/very-long-image-url',
  })),
  warnings: [],
};

function xlsxFile(name = 'meituan.xlsx'): File {
  return new File([new Uint8Array(16)], name, {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  });
}

function jsonResponse(body: unknown, status = 200, headerCode?: string): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    headers: { get: (name: string) => (name.toLowerCase() === 'x-error-code' ? headerCode ?? null : null) },
    json: async () => body,
    text: async () => JSON.stringify(body ?? {}),
  } as unknown as Response;
}

function renderDialog(onImported = vi.fn(), onClose = vi.fn()) {
  return render(
    <I18nProvider>
      <OtaReviewImportDialog open onClose={onClose} onImported={onImported} />
    </I18nProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

beforeEach(() => {
  vi.unstubAllGlobals();
});

describe('OtaReviewImportDialog', () => {
  it('上传后显示 profile 名、关键列与数字统计，不渲染点评正文与其它原表列', async () => {
    const upload = vi.spyOn(api, 'uploadWithProgress').mockImplementation(async () => CREATE as never);
    const onImported = vi.fn();
    renderDialog(onImported);

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [xlsxFile()] } });

    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();
    expect(screen.getByTestId('ota-import-profile').textContent).toBe('美团-大众点评');
    expect(screen.getByText('正文列：').textContent).toContain('正文列');
    expect(document.body.textContent).toContain('评价');
    expect(document.body.textContent).toContain('评分');
    expect(document.body.textContent).toContain('79');

    // 数字统计替代文字预览：三张指标卡（解析行数 / 跳过空行 / 告警）
    const stats = screen.getByTestId('ota-import-stats');
    expect(stats.textContent).toContain('解析行数');
    expect(stats.textContent).toContain('79');
    expect(stats.textContent).toContain('跳过空行');
    expect(stats.textContent).toContain('3');
    expect(stats.textContent).toContain('告警');

    // 关键回归：正文预览已移除，长点评不会再把弹窗撑破
    expect(screen.queryAllByTestId('ota-import-preview-row')).toHaveLength(0);
    expect(document.body.textContent).not.toContain('第 1 条点评内容');
    expect(document.body.textContent).not.toContain('不应出现在页面上的原表列');
    expect(document.body.textContent).not.toContain('very-long-image-url');

    fireEvent.click(screen.getByRole('button', { name: '确认导入' }));
    expect(onImported).toHaveBeenCalledTimes(1);
    expect(onImported.mock.calls[0][0]).toMatchObject({ id: 'job-1' });
    expect(upload).toHaveBeenCalledTimes(1);
  });

  it('识别失败时出现手工映射下拉，重试时把 column_map_json 传给上传接口', async () => {
    const upload = vi
      .spyOn(api, 'uploadWithProgress')
      .mockRejectedValueOnce(
        new ApiError(
          400,
          JSON.stringify({ detail: '未匹配到必需表头：文本内容' }),
          'Bad Request',
          OTA_IMPORT_ERROR_CODES.IMPORT_PROFILE_NOT_MATCHED,
        ),
      )
      .mockImplementation(async () => CREATE as never);
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ profiles: [PROFILE] })));
    renderDialog();

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [xlsxFile()] } });

    expect(await screen.findByText(/未匹配到必需表头/)).toBeTruthy();
    const contentSelect = await screen.findByLabelText('正文列');
    expect(screen.getByLabelText('评分列')).toBeTruthy();
    expect(screen.getByLabelText('评分格式')).toBeTruthy();
    // 下拉项来自 :import-profiles 的表头清单
    expect(Array.from(contentSelect.querySelectorAll('option')).some((option) => option.value === '文本内容')).toBe(true);

    fireEvent.change(contentSelect, { target: { value: '文本内容' } });
    fireEvent.click(screen.getByRole('button', { name: '使用映射重试' }));

    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    // uploadWithProgress(path, file, queryParams, onProgress, signal, extraFields)
    expect(upload.mock.calls[1][5]).toEqual({
      column_map_json: JSON.stringify({ score_parser: 'none', content: '文本内容', reply: [] }),
    });
    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();
  });

  it('非法后缀/超限时本地拦截，不发起上传', () => {
    const upload = vi.spyOn(api, 'uploadWithProgress').mockImplementation(async () => CREATE as never);
    renderDialog();

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), {
      target: { files: [new File([new Uint8Array(4)], 'notes.txt')] },
    });
    expect(screen.getByText('仅支持 .xlsx 文件')).toBeTruthy();
    expect(upload).not.toHaveBeenCalled();

    const huge = new File([new Uint8Array(2)], 'huge.xlsx');
    Object.defineProperty(huge, 'size', { value: 20 * 1024 * 1024 + 1 });
    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [huge] } });
    expect(screen.getByText('文件不能超过 20MB')).toBeTruthy();
    expect(upload).not.toHaveBeenCalled();
  });

  it('ApiError.code 能取到 X-Error-Code 头里的 import/hearts 错误码', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('IMPORT_PROFILE_NOT_MATCHED')) {
          return jsonResponse(
            { detail: '未匹配到必需表头' },
            400,
            OTA_IMPORT_ERROR_CODES.IMPORT_PROFILE_NOT_MATCHED,
          );
        }
        return jsonResponse({ detail: '未配置' }, 503, OTA_IMPORT_ERROR_CODES.HEARTS_NOT_CONFIGURED);
      }),
    );

    await expect(fetchOtaReviewJobs({ status: 'IMPORT_PROFILE_NOT_MATCHED' })).rejects.toMatchObject({
      name: 'ApiError',
      code: 'IMPORT_PROFILE_NOT_MATCHED',
    });
    await expect(fetchOtaReviewJobs({ status: 'HEARTS_NOT_CONFIGURED' })).rejects.toMatchObject({
      name: 'ApiError',
      code: 'HEARTS_NOT_CONFIGURED',
    });
  });
});
