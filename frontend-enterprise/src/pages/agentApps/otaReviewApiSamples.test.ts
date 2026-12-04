import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import { describe, expect, it } from 'vitest';

import { buildOtaReviewApiSamples, otaReviewRequestBodyPreview } from './otaReviewApiSamples';

const ENDPOINT = 'https://staffdeck.example.com/api/v1/ota-review';

function hasCjk(value: string): boolean {
  return /[\u3400-\u9fff]/.test(value);
}

/** 生成出来的示例里带真实中文评价文本，但**源码**不能有中文字面量。 */
function sourceFileText(): string {
  const path = fileURLToPath(new URL('./otaReviewApiSamples.ts', import.meta.url));
  return readFileSync(path, 'utf8');
}

describe('buildOtaReviewApiSamples', () => {
  it('hits the given endpoint in every language', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);

    expect(samples.curl).toContain(`curl -X POST '${ENDPOINT}'`);
    expect(samples.python).toContain(`ENDPOINT = "${ENDPOINT}"`);
    expect(samples.node).toContain(`const ENDPOINT = '${ENDPOINT}';`);
  });

  it('uses the placeholder key instead of a real secret', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);
    for (const code of [samples.curl, samples.python, samples.node]) {
      expect(code).toContain('sd_live_REPLACE_WITH_YOUR_KEY');
      expect(code).not.toMatch(/sd_live_[A-Za-z0-9]{16,}/);
    }
  });

  it('sends a 2-item batch in every language', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);

    for (const code of [samples.curl, samples.python, samples.node]) {
      // JSON 用双引号、JS 对象字面量用单引号：两种都认
      expect(/["']r1["']/.test(code)).toBe(true);
      expect(/["']r2["']/.test(code)).toBe(true);
      // 只有 r1 / r2 两条，不要出现第三条
      expect(code).not.toMatch(/["']r3["']/);
      expect(code).toContain('max_tags');
    }
  });

  it('posts JSON with the bearer header', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);

    expect(samples.curl).toContain("-H 'Content-Type: application/json'");
    expect(samples.curl).toContain('-d ');
    expect(samples.python).toContain('"Content-Type": "application/json"');
    expect(samples.python).toContain('data=json.dumps(payload)');
    expect(samples.node).toContain("'Content-Type': 'application/json'");
    expect(samples.node).toContain('JSON.stringify(payload)');
  });

  it('never carries a model_config_id: the model is configured server side', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);
    for (const code of [samples.curl, samples.python, samples.node]) {
      expect(code).not.toContain('model_config_id');
    }
  });

  it('shows how to read polarity / tags / per-item error out of the response', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);

    expect(samples.python).toContain('body["results"]');
    expect(samples.python).toContain('row["polarity"]');
    expect(samples.python).toContain('tag["detail"]');
    expect(samples.node).toContain('body.results');
    expect(samples.node).toContain('row.polarity');
    expect(samples.node).toContain('tag.detail');
    expect(samples.node).toContain('row.error');
  });

  it('keeps the sample SOURCE file free of CJK so npm run i18n:check stays clean', () => {
    // 源码零中文字面量；中文只在运行时由 \uXXXX 还原进示例文本
    expect(hasCjk(sourceFileText().replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, ''))).toBe(false);
  });

  it('emits valid JSON payload for the batch body', () => {
    const samples = buildOtaReviewApiSamples(ENDPOINT);
    // curl 的 -d 之后的单引号内就是请求体
    const payload = samples.curl.slice(samples.curl.indexOf('-d ') + 3).replace(/^'|'$/g, '');
    const parsed = JSON.parse(payload) as {
      reviews: { id: string; text: string }[];
      max_tags: number;
    };
    expect(parsed.reviews).toHaveLength(2);
    expect(parsed.reviews[0].id).toBe('r1');
    expect(parsed.reviews[1].id).toBe('r2');
    expect(parsed.max_tags).toBe(6);
    // 转义还原后是真正的中文评价文本（源码里没有中文字面量）
    expect(parsed.reviews[0].text).toBe('菜品很新鲜，服务员也热情，下次还来');
    expect(parsed.reviews[1].text).toBe('等了四十分钟才上菜，菜还是凉的');
  });
});

describe('otaReviewRequestBodyPreview', () => {
  it('renders a readable body with two reviews that parses as JSON', () => {
    const preview = otaReviewRequestBodyPreview();
    expect(preview).toContain('"reviews"');
    expect(preview).toContain('"max_tags": 6');
    expect(() => JSON.parse(preview)).not.toThrow();
  });
});