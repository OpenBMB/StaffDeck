import { describe, expect, it } from 'vitest';

import { OTA_REVIEW_MAX_CHARS } from '@/api/otaReview';

import {
  isPlaceholder,
  splitAndSummarize,
  splitReviews,
  summarize,
  summarizeItems,
  toRequestItems,
} from './otaReviewSplit';

describe('splitReviews', () => {
  it('按空行切分：一个或多个空行都算分隔，行内换行保留在同一条', () => {
    const items = splitReviews('第一条\n同一段落\n\n第二条\n\n\n第三条');
    expect(items.map((item) => item.text)).toEqual([
      '第一条\n同一段落',
      '第二条',
      '第三条',
    ]);
    expect(items.map((item) => item.index)).toEqual([0, 1, 2]);
  });

  it('只有一个模式：单换行不分条', () => {
    // 一行一条的导出不能按换行切，否则同一条评价的多行结构会被拆散
    expect(splitReviews('第一行\n第二行')).toHaveLength(1);
  });

  it('连续多个空行只算一个分隔符，不切出空条目', () => {
    const items = splitReviews('A\n\n\n\nB');
    expect(items.map((item) => item.text)).toEqual(['A', 'B']);
  });

  it('段首段尾多余空行不产生空条目', () => {
    const items = splitReviews('\n\n  A  \n\nB\n\n\n');
    expect(items.map((item) => item.text)).toEqual(['A', 'B']);
  });

  it('丢掉空条目，但保留占位符条目', () => {
    const items = splitReviews('\n\n第一条\n\n\n\n-\n\n——\n\n');
    expect(items.map((item) => item.text)).toEqual(['第一条', '-', '——']);
    expect(items.map((item) => item.placeholder)).toEqual([false, true, true]);
  });

  it('归一化换行与全角空格，并去掉首尾空白', () => {
    const items = splitReviews('  第一条\r\n正文\u3000结尾  ');
    expect(items[0].text).toBe('第一条\n正文 结尾');
  });

  it('id 按顺序生成，用于把结果对回输入行', () => {
    const items = splitReviews('a\n\nb\n\nc');
    expect(items.map((item) => item.id)).toEqual(['r1', 'r2', 'r3']);
  });

  it('空文本返回空数组', () => {
    expect(splitReviews('')).toEqual([]);
    expect(splitReviews('   \n\n  ')).toEqual([]);
  });

  it('超过单条上限的条目打上 truncated 标记', () => {
    const long = 'a'.repeat(OTA_REVIEW_MAX_CHARS);
    const items = splitReviews(`${long}\n\n短一条`);
    expect(items[0].truncated).toBe(false);
    expect(items[0].chars).toBe(OTA_REVIEW_MAX_CHARS);

    const longer = 'b'.repeat(OTA_REVIEW_MAX_CHARS + 1);
    const items2 = splitReviews(longer);
    expect(items2[0].truncated).toBe(true);
    expect(items2[0].chars).toBe(OTA_REVIEW_MAX_CHARS + 1);
  });
});

describe('isPlaceholder', () => {
  it('识别常见占位符', () => {
    for (const text of ['-', '——', '无', '暂无', '此用户未填写评价内容', '未评价', 'N/A', '', '   ']) {
      expect(isPlaceholder(text)).toBe(true);
    }
  });

  it('纯标点/符号也算占位符', () => {
    expect(isPlaceholder('。。。')).toBe(true);
    expect(isPlaceholder('...')).toBe(true);
    expect(isPlaceholder('—')).toBe(true);
  });

  it('正常评价不会被误判（含「无」「-」但成句）', () => {
    for (const text of ['无人机航拍很爽', '房间里没有热水', '菜品一般-还行吧', '餐厅在二楼，晚上七点营业']) {
      expect(isPlaceholder(text)).toBe(false);
    }
  });
});

describe('summarize', () => {
  it('统计条数、总字数、占位符条数与待提交条数', () => {
    const summary = summarize('第一条\n\n-\n\n第三条内容');
    expect(summary.count).toBe(3);
    expect(summary.totalChars).toBe('第一条'.length + 1 + '第三条内容'.length);
    expect(summary.placeholderCount).toBe(1);
    expect(summary.submitCount).toBe(2);
    expect(summary.overBatchLimit).toBe(false);
    expect(summary.truncatedIndexes).toEqual([]);
  });

  it('>200 条时置 overBatchLimit（默认上限取后端 200）', () => {
    const text = Array.from({ length: 201 }, (_, index) => `评价${index}`).join('\n\n');
    const summary = summarize(text);
    expect(summary.count).toBe(201);
    expect(summary.overBatchLimit).toBe(true);

    const ok = summarize(
      Array.from({ length: 200 }, (_, index) => `评价${index}`).join('\n\n'),
    );
    expect(ok.overBatchLimit).toBe(false);
  });

  it('上限可由调用方覆盖（取自 api-access 的 max_batch）', () => {
    const summary = summarize('a\n\nb\n\nc', 2);
    expect(summary.overBatchLimit).toBe(true);
  });

  it('列出超长条目的下标', () => {
    const long = 'a'.repeat(OTA_REVIEW_MAX_CHARS + 5);
    const summary = summarize(`短的\n\n${long}\n\n也短`);
    expect(summary.truncatedIndexes).toEqual([1]);
  });
});

describe('summarizeItems', () => {
  it('与 summarize 同一套口径', () => {
    const text = 'a\n\n-\n\n' + 'b'.repeat(OTA_REVIEW_MAX_CHARS + 1);
    const items = splitReviews(text);
    expect(summarizeItems(items)).toEqual(summarize(text));
  });
});

describe('splitAndSummarize', () => {
  it('一次给出 items 与汇总', () => {
    const result = splitAndSummarize('甲\n\n乙');
    expect(result.items).toHaveLength(2);
    expect(result.count).toBe(2);
    expect(result.submitCount).toBe(2);
  });
});

describe('toRequestItems', () => {
  it('占位符不提交模型；超长条目原样提交（截断交给后端）', () => {
    const long = 'a'.repeat(OTA_REVIEW_MAX_CHARS + 10);
    const items = splitReviews(`正常一条\n\n-\n\n${long}`);
    const payload = toRequestItems(items);
    expect(payload.map((item) => item.id)).toEqual(['r1', 'r3']);
    expect(payload[1].text).toHaveLength(OTA_REVIEW_MAX_CHARS + 10);
    // 请求体只有 id / text：没有 polarity、没有 model_config_id
    expect(Object.keys(payload[0]).sort()).toEqual(['id', 'text']);
  });
});