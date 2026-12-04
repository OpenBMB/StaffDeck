import { describe, expect, it } from 'vitest';

import { ApiError } from './client';

describe('ApiError', () => {
  it('preserves a structured backend error code and human-readable message', () => {
    const error = new ApiError(404, JSON.stringify({
      detail: {
        code: 'EVOLUTION_FEEDBACK_NOT_FOUND',
        message: '未找到可用于改进的 Skill 或 SOP 反馈',
      },
    }), 'Not Found');

    expect(error.code).toBe('EVOLUTION_FEEDBACK_NOT_FOUND');
    expect(error.message).toBe('未找到可用于改进的 Skill 或 SOP 反馈');
  });

  it('keeps validation detail formatting compatible', () => {
    const error = new ApiError(422, JSON.stringify({
      detail: [{ loc: ['body', 'name'], msg: 'Field required' }],
    }), 'Unprocessable Entity');

    expect(error.code).toBeUndefined();
    expect(error.message).toBe('body.name: Field required');
  });

  it('recognizes a stable error code returned as a string detail', () => {
    const error = new ApiError(422, JSON.stringify({
      detail: 'MODEL_PROTOCOL_OPTIONS_INVALID',
    }), 'Unprocessable Entity');

    expect(error.code).toBe('MODEL_PROTOCOL_OPTIONS_INVALID');
    expect(error.message).toBe('MODEL_PROTOCOL_OPTIONS_INVALID');
  });

  // ---- 两端错误形态差异（见 docs/ota-review/ARCH.md「对接方必读」）----

  it('falls back to the X-Error-Code header when the body has no code (enterprise OTA)', () => {
    // 企业端 `ota-review:*` 的 body 只有 {detail: "<中文>"}，稳定 code 在响应头里
    const error = new ApiError(
      400,
      JSON.stringify({ detail: '单次最多分析 200 条评价，当前 201 条。请分批提交。' }),
      'Bad Request',
      'INVALID_REQUEST',
    );

    expect(error.code).toBe('INVALID_REQUEST');
    expect(error.message).toBe('单次最多分析 200 条评价，当前 201 条。请分批提交。');
  });

  it('prefers the body code over the header (body is the more specific source)', () => {
    // 两端形态同时存在时以 body 为准：开放 API 的 problem+json 就是这种
    const error = new ApiError(
      400,
      JSON.stringify({ code: 'BODY_CODE', detail: '来自 body 的说明' }),
      'Bad Request',
      'HEADER_CODE',
    );

    expect(error.code).toBe('BODY_CODE');
    expect(error.message).toBe('来自 body 的说明');
  });

  it('ignores an unstable header value instead of exposing garbage', () => {
    const error = new ApiError(500, '', 'Internal Server Error', 'not-a-code');
    expect(error.code).toBeUndefined();
    expect(error.message).toBe('Internal Server Error');
  });

  it('parses the open API problem+json shape (code lives at the body top level)', () => {
    // 开放 API 走 RFC7807 风格：code 在顶层、没有 X-Error-Code 头
    const error = new ApiError(400, JSON.stringify({
      type: 'urn:staffdeck:error:invalid_request',
      title: 'INVALID_REQUEST',
      status: 400,
      code: 'INVALID_REQUEST',
      detail: '单次最多分析 200 条评价，当前 201 条。请分批提交。',
      request_id: '',
    }), 'Bad Request');

    expect(error.code).toBe('INVALID_REQUEST');
    expect(error.message).toBe('单次最多分析 200 条评价，当前 201 条。请分批提交。');
  });

  it('parses problem+json VALIDATION_ERROR with a semantic errors array', () => {
    const error = new ApiError(422, JSON.stringify({
      type: 'urn:staffdeck:error:validation_error',
      title: 'VALIDATION_ERROR',
      status: 422,
      code: 'VALIDATION_ERROR',
      detail: 'The request payload is invalid.',
      request_id: '',
      errors: [{ path: 'body.model_config_id', message: 'Extra inputs are not permitted', type: 'extra_forbidden' }],
    }), 'Unprocessable Entity');

    expect(error.code).toBe('VALIDATION_ERROR');
    expect(error.message).toBe('The request payload is invalid.');
  });

  it('leaves both code sources undefined for framework 401 (no header, plain detail)', () => {
    // 企业端未登录不经过 `_ota_http_error()`，所以没有 X-Error-Code 头
    const error = new ApiError(401, JSON.stringify({ detail: 'Not authenticated' }), 'Unauthorized');
    expect(error.code).toBeUndefined();
    expect(error.message).toBe('Not authenticated');
  });
});
