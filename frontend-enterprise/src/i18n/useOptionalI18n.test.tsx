// @vitest-environment jsdom

/**
 * QA 独立验证（严过关）：`useOptionalI18n()` 是这次改动新导出的公共 API，
 * 风险最高 —— 它同时被「有 Provider 的应用」与「无 Provider 的隔离单测」
 * 两条路径调用。这里把两条路径都钉死，并验证它与既有 `useI18n()` 等价。
 */

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { I18nProvider, useI18n, useOptionalI18n } from './index';

const STORAGE_KEY = 'staffdeck_locale';

function OptionalProbe() {
  const { t } = useOptionalI18n();
  return (
    <div>
      <span data-testid="label">{t('复制消息')}</span>
      <span data-testid="failure">{t('复制失败，请手动复制')}</span>
      {/* 故意用词库里不存在的源串，单独验证回落路径的占位符插值 */}
      <span data-testid="interpolated">{t('QA测试 {0}', { 0: 3 })}</span>
    </div>
  );
}

describe('useOptionalI18n 公共 API', () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = 'zh-CN';
  });

  afterEach(cleanup);

  it('没有 Provider 时回落中文源文案且不抛错', () => {
    render(<OptionalProbe />);

    // 旧的 useI18n() 在这里会抛 'useI18n must be used inside I18nProvider'
    expect(screen.getByTestId('label').textContent).toBe('复制消息');
    expect(screen.getByTestId('failure').textContent).toBe('复制失败，请手动复制');
    expect(screen.getByTestId('interpolated').textContent).toBe('QA测试 3');
  });

  it('有 Provider 且 locale=zh-CN 时返回中文', () => {
    window.localStorage.setItem(STORAGE_KEY, 'zh-CN');
    render(<I18nProvider><OptionalProbe /></I18nProvider>);

    expect(screen.getByTestId('label').textContent).toBe('复制消息');
    expect(screen.getByTestId('failure').textContent).toBe('复制失败，请手动复制');
  });

  it('有 Provider 且 locale=en-US 时返回 en.json 译文', () => {
    window.localStorage.setItem(STORAGE_KEY, 'en-US');
    render(<I18nProvider><OptionalProbe /></I18nProvider>);

    expect(screen.getByTestId('label').textContent).toBe('Copy message');
    expect(screen.getByTestId('failure').textContent).toBe('Copy failed. Please copy manually');
    // 词库里没有的源串仍回落原文，插值照常生效
    expect(screen.getByTestId('interpolated').textContent).toBe('QA测试 3');
  });

  it('有 Provider 时与既有 useI18n() 输出完全一致（未破坏既有调用方）', () => {
    window.localStorage.setItem(STORAGE_KEY, 'en-US');

    function DualProbe() {
      const optional = useOptionalI18n();
      const required = useI18n();
      return (
        <div>
          <span data-testid="optional">{optional.t('复制消息')}</span>
          <span data-testid="required">{required.t('复制消息')}</span>
        </div>
      );
    }

    render(<I18nProvider><DualProbe /></I18nProvider>);

    expect(screen.getByTestId('optional').textContent)
      .toBe(screen.getByTestId('required').textContent);
    expect(screen.getByTestId('optional').textContent).toBe('Copy message');
  });
});
