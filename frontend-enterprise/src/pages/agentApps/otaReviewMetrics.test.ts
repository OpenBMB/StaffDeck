import { describe, expect, it } from 'vitest';

import { formatElapsedMs, formatTokenAmount } from './otaReviewMetrics';

describe('formatTokenAmount', () => {
  it('小于 1000 原样显示', () => {
    expect(formatTokenAmount(0)).toBe('0');
    expect(formatTokenAmount(undefined)).toBe('0');
    expect(formatTokenAmount(999)).toBe('999');
  });

  it('K / M 保留两位小数', () => {
    expect(formatTokenAmount(1000)).toBe('1.00K');
    expect(formatTokenAmount(1234)).toBe('1.23K');
    expect(formatTokenAmount(123_456)).toBe('123.46K');
    expect(formatTokenAmount(1_234_567)).toBe('1.23M');
    expect(formatTokenAmount(12_000_000)).toBe('12.00M');
  });

  it('四舍五入到 1000.00K 时进位成 M', () => {
    expect(formatTokenAmount(999_999)).toBe('1.00M');
    expect(formatTokenAmount(999_994)).toBe('999.99K');
  });
});

describe('formatElapsedMs', () => {
  it('0 / 缺省显示 —', () => {
    expect(formatElapsedMs(0)).toBe('—');
    expect(formatElapsedMs(undefined)).toBe('—');
    expect(formatElapsedMs(Number.NaN)).toBe('—');
  });

  it('毫秒 / 秒 / 分 / 小时分级', () => {
    expect(formatElapsedMs(320)).toBe('320ms');
    expect(formatElapsedMs(12_340)).toBe('12.3s');
    expect(formatElapsedMs(125_000)).toBe('2分05秒');
    expect(formatElapsedMs(3_900_000)).toBe('1小时05分');
  });
});