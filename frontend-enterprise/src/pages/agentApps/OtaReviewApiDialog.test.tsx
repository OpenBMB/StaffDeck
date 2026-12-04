// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '@/i18n';

import OtaReviewApiDialog from './OtaReviewApiDialog';

function jsonCapable(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    json: async () => body,
    text: async () => JSON.stringify(body ?? {}),
  } as unknown as Response;
}

//: 与后端 `OtaReviewApiAccessResponse` 逐字段对应。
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

function renderDialog(onClose = vi.fn()) {
  return render(
    <I18nProvider>
      <OtaReviewApiDialog open onClose={onClose} />
    </I18nProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('OtaReviewApiDialog', () => {
  it('接入信息条的值全部取自 :api-access', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonCapable(ACCESS)));
    renderDialog();

    expect(await screen.findByText('API 接入 · OTA 渠道评价分析')).toBeTruthy();
    expect(await screen.findByText('https://staffdeck.example.com/api/v1/ota-review')).toBeTruthy();
    expect(screen.getAllByText('ota-review:run').length).toBeGreaterThan(0);
    expect(screen.getByText('1203')).toBeTruthy();
    expect(screen.getByText(/200 条 \/ 次，单条 1500 字/)).toBeTruthy();
    // 生效模型只读展示（值来自 :api-access），不提供选择
    expect(screen.getByText('qwen-plus')).toBeTruthy();
  });

  it('三个 tab 的示例都是 2 条批量', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonCapable(ACCESS)));
    renderDialog();

    await screen.findByText('API 接入 · OTA 渠道评价分析');

    for (const language of ['curl', 'python', 'node'] as const) {
      await userEvent.setup().click(screen.getByRole('tab', { name: new RegExp(language, 'i') }));
      const sample = await screen.findByTestId(`ota-review-api-sample-${language}`);
      expect(sample.textContent).toContain('r1');
      expect(sample.textContent).toContain('r2');
      expect(sample.textContent).toContain('sd_live_REPLACE_WITH_YOUR_KEY');
      // 请求体没有 model_config_id：模型由服务端按功能配置
      expect(sample.textContent).not.toContain('model_config_id');
    }
  });

  it('接口未就绪时用兜底值占位，不崩也不白屏', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new Error('network down');
    }));
    renderDialog();

    // 兜底端点 = 当前 origin + /api/v1/ota-review
    expect(await screen.findByText('http://localhost/api/v1/ota-review')).toBeTruthy();
    expect(await screen.findByTestId('ota-review-api-sample-curl')).toBeTruthy();
  });

  it('配置侧安全 warning 在弹窗内可见', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonCapable({
      ...ACCESS,
      warnings: ['model_profiles.json 使用了明文 api_key，建议改用 ${ENV} 引用'],
    })));
    renderDialog();

    expect(await screen.findByText(/配置侧有 1 条告警/)).toBeTruthy();
    expect(screen.getByText(/使用了明文 api_key/)).toBeTruthy();
  });

  it('字段说明与错误码表都在，且不再列出 catalog_version / model_config_id', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonCapable(ACCESS)));
    renderDialog();

    await screen.findByText('字段说明');
    expect(screen.getByText('错误码')).toBeTruthy();
    expect(screen.getByText('CATALOG_NOT_READY')).toBeTruthy();
    expect(screen.getByText('FEATURE_MODEL_NOT_CONFIGURED')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('reviews[].channel')).toBeTruthy());
    // 这两个字段不进接入契约：模型与标签库版本都由服务端决定
    expect(screen.queryByText('model_config_id')).toBeNull();
    expect(screen.queryByText('catalog_version')).toBeNull();
  });

  it('复制示例走剪贴板', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonCapable(ACCESS)));
    renderDialog();
    await screen.findByText('API 接入 · OTA 渠道评价分析');

    const user1 = userEvent.setup();
    // userEvent.setup() 自带 clipboard 桩，先 setup 再覆盖才能断言
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });

    await user1.click(screen.getByRole('button', { name: /复制/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    expect(String(writeText.mock.calls[0][0])).toContain('curl -X POST');
  });
});