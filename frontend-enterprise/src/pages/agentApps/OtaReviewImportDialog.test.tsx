// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, api } from '@/api/client';
import {
  OTA_IMPORT_ERROR_CODES,
  OTA_REVIEW_IMPORT_PATH,
  OTA_REVIEW_IMPORT_PREVIEW_PATH,
  fetchOtaReviewJobs,
  type OtaReviewImportCreateResponse,
  type OtaReviewImportPreviewResponse,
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

/** `:import:preview` 的响应：只有解析结果，**没有 job**。 */
const PREVIEW_RESPONSE: OtaReviewImportPreviewResponse = {
  profile: PROFILE,
  headers: ['评价', '评分', '门店名称', '图片内容'],
  column_map: { score_parser: 'float_0_5', content: '评价', rating: '评分' },
  total_rows: 79,
  skipped_rows: 3,
  warnings: [],
};

/** 手工映射重试后的预览结果：采用请求里带来的 column_map。 */
const PREVIEW_MANUAL_RESPONSE: OtaReviewImportPreviewResponse = {
  profile: PROFILE,
  headers: ['文本内容', '门店名称'],
  column_map: { score_parser: 'none', content: '文本内容', reply: [] },
  total_rows: 79,
  skipped_rows: 3,
  warnings: [],
};

/** `:import` 的响应：真正建出来的任务。 */
const CREATE_RESPONSE: OtaReviewImportCreateResponse = {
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

const MANUAL_COLUMN_MAP_JSON = JSON.stringify({
  score_parser: 'none',
  content: '文本内容',
  reply: [],
});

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

/** `uploadWithProgress` 的第六个参数是 extraFields（见 `api/client`）。 */
const EXTRA_FIELDS_INDEX = 5;
const PATH_INDEX = 0;

function renderDialog(onImported = vi.fn(), onClose = vi.fn()) {
  const utils = render(
    <I18nProvider>
      <OtaReviewImportDialog open onClose={onClose} onImported={onImported} />
    </I18nProvider>,
  );
  return { ...utils, onImported, onClose };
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
  it('选择文件只做解析预览，点「确认导入」才建单', async () => {
    const upload = vi
      .spyOn(api, 'uploadWithProgress')
      .mockImplementation(async (path: string) =>
        (path === OTA_REVIEW_IMPORT_PREVIEW_PATH ? PREVIEW_RESPONSE : CREATE_RESPONSE) as never,
      );
    const onImported = vi.fn();
    const onClose = vi.fn();
    renderDialog(onImported, onClose);

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [xlsxFile()] } });

    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();
    expect(screen.getByTestId('ota-import-profile').textContent).toBe('美团-大众点评');
    expect(screen.getByText('正文列：').textContent).toContain('正文列');
    expect(document.body.textContent).toContain('评价');
    expect(document.body.textContent).toContain('评分');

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

    // 核心回归点：选文件只打预览接口一次，**没有建单、没有回调**
    expect(upload).toHaveBeenCalledTimes(1);
    expect(upload.mock.calls[0][PATH_INDEX]).toBe(OTA_REVIEW_IMPORT_PREVIEW_PATH);
    expect(onImported).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '确认导入' }));

    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    expect(upload.mock.calls[1][PATH_INDEX]).toBe(OTA_REVIEW_IMPORT_PATH);
    expect(onImported).toHaveBeenCalledTimes(1);
    expect(onImported.mock.calls[0][0]).toMatchObject({ id: 'job-1' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('识别失败时出现手工映射下拉，预览与建单都带同一个 column_map_json', async () => {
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
      .mockImplementation(async (path: string) =>
        (path === OTA_REVIEW_IMPORT_PREVIEW_PATH ? PREVIEW_MANUAL_RESPONSE : CREATE_RESPONSE) as never,
      );
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ profiles: [PROFILE] })));
    const onImported = vi.fn();
    renderDialog(onImported);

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
    // 重试仍然只是预览，不建单
    expect(upload.mock.calls[1][PATH_INDEX]).toBe(OTA_REVIEW_IMPORT_PREVIEW_PATH);
    expect(upload.mock.calls[1][EXTRA_FIELDS_INDEX]).toEqual({ column_map_json: MANUAL_COLUMN_MAP_JSON });
    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();
    expect(onImported).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '确认导入' }));

    await waitFor(() => expect(upload).toHaveBeenCalledTimes(3));
    expect(upload.mock.calls[2][PATH_INDEX]).toBe(OTA_REVIEW_IMPORT_PATH);
    // 手工映射必须带到建单请求，否则后端会二次识别出不同结果
    expect(upload.mock.calls[2][EXTRA_FIELDS_INDEX]).toEqual({ column_map_json: MANUAL_COLUMN_MAP_JSON });
    expect(onImported).toHaveBeenCalledTimes(1);
  });

  it('预览成功但建单失败时保持弹窗打开并给出错误提示', async () => {
    const upload = vi
      .spyOn(api, 'uploadWithProgress')
      .mockImplementationOnce(async () => PREVIEW_RESPONSE as never)
      .mockImplementationOnce(async () => {
        throw new ApiError(
          409,
          JSON.stringify({ detail: '已有 3 个导入任务在运行，请稍后再试' }),
          'Conflict',
          OTA_IMPORT_ERROR_CODES.IMPORT_TOO_MANY_RUNNING_JOBS,
        );
      });
    const onImported = vi.fn();
    const onClose = vi.fn();
    renderDialog(onImported, onClose);

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [xlsxFile()] } });
    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '确认导入' }));

    // 后端预览不占并发名额，建单时才可能撞上限——文案要指向「等任务跑完」而不是文件问题
    expect(await screen.findByText(/有进行中的导入任务，请等待完成后再试/)).toBeTruthy();
    expect(upload).toHaveBeenCalledTimes(2);
    expect(onImported).not.toHaveBeenCalled();
    // 失败时**不关闭**弹窗，用户还能改映射重试或取消
    expect(onClose).not.toHaveBeenCalled();
    // 预览结果保留在页面上，按钮回到可再次点击的状态
    expect(screen.getByTestId('ota-import-profile')).toBeTruthy();
    expect(screen.getByRole('button', { name: '确认导入' })).toBeTruthy();
  });

  it('IMPORT_EMPTY_SHEET 时仍给出手工映射自救入口，且引导语不指认单一成因', async () => {
    // 后端表头定位在手工映射校验之前，正文列选错会得到 EMPTY_SHEET 而不是
    // COLUMN_MAP_INVALID。若前端只挂两个码，用户会卡在「文件没数据」且无路可走。
    // 注意：同一个码还覆盖「表头定位成功但零数据行」，引导语不能押某一种成因。
    const upload = vi
      .spyOn(api, 'uploadWithProgress')
      .mockRejectedValueOnce(
        new ApiError(
          400,
          JSON.stringify({ detail: 'Excel 中没有有效数据行' }),
          'Bad Request',
          OTA_IMPORT_ERROR_CODES.IMPORT_EMPTY_SHEET,
        ),
      )
      .mockImplementation(async (path: string) =>
        (path === OTA_REVIEW_IMPORT_PREVIEW_PATH ? PREVIEW_MANUAL_RESPONSE : CREATE_RESPONSE) as never,
      );
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ profiles: [PROFILE] })));
    renderDialog();

    fireEvent.change(screen.getByLabelText('选择 .xlsx 文件'), { target: { files: [xlsxFile()] } });

    expect(await screen.findByText(/Excel 中没有有效数据行/)).toBeTruthy();
    // 只锁关键片段（不锁整句，避免以后微调文案就断）：引导语要同时提到
    // 「表头没定位到」与「表里没有数据行」两半，否则零数据行那类用户会被带偏。
    expect(screen.getByText(/未能定位表头/)).toBeTruthy();
    expect(screen.getByText(/表中没有数据行/)).toBeTruthy();
    // 不能出现只在「正文列选错」这一种成因下成立的判断
    expect(document.body.textContent).not.toContain('正文列可能选错');
    const contentSelect = await screen.findByLabelText('正文列');

    fireEvent.change(contentSelect, { target: { value: '文本内容' } });
    fireEvent.click(screen.getByRole('button', { name: '使用映射重试' }));

    // 自救成功：重试仍只打预览接口，拿到可展示结果
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    expect(upload.mock.calls[1][PATH_INDEX]).toBe(OTA_REVIEW_IMPORT_PREVIEW_PATH);
    expect(upload.mock.calls[1][EXTRA_FIELDS_INDEX]).toEqual({ column_map_json: MANUAL_COLUMN_MAP_JSON });
    expect(await screen.findByTestId('ota-import-profile')).toBeTruthy();
  });

  it('非法后缀/超限时本地拦截，不发起上传', () => {
    const upload = vi
      .spyOn(api, 'uploadWithProgress')
      .mockImplementation(async () => PREVIEW_RESPONSE as never);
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
