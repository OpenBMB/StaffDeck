/**
 * Streamable HTTP socket-timeout regression tests.
 *
 * A stateless JSON-response MCP server sends response headers only after the
 * tool finishes. Undici's default 300 s `headersTimeout`/`bodyTimeout` used to
 * fail every longer call as `fetch failed` and leave the SDK's abandoned
 * request hanging on the server. These tests run the REAL transport against a
 * local hanging fixture and assert the socket deadline follows
 * `toolCallTimeoutMs`, plus the pure timeout math.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { Context } from '@deepseek-ai/cordis'
import SystemPrompt from '@deepseek-ai/dsh-system-prompt'
import ToolRuntime from '@deepseek-ai/dsh-tools'
import { ToolCallId } from '@deepseek-ai/dsh-llm'
import { apply } from '@deepseek-ai/dsh-mcp-client/src/index.ts'
import {
  HTTP_SOCKET_TIMEOUT_GRACE_MS,
  httpSocketTimeoutMs,
} from '@deepseek-ai/dsh-mcp-client/src/transport.ts'
import type { Config } from '@deepseek-ai/dsh-mcp-client'
import { startHttpMcpFixture, type HttpMcpFixture, type SlowCall } from './http-fixture.ts'

async function mountRegistry(): Promise<Context> {
  const ctx = new Context()
  await ctx.plugin(SystemPrompt)
  await ctx.plugin(ToolRuntime)
  return ctx
}

describe('httpSocketTimeoutMs', () => {
  it('rounds the call timeout up, then adds one grace second', () => {
    expect(httpSocketTimeoutMs(600_000)).toBe(601_000)
    expect(httpSocketTimeoutMs(1200.4)).toBe(2_201)
  })

  it('never goes below the grace floor or above the timer ceiling', () => {
    expect(httpSocketTimeoutMs(0)).toBe(HTTP_SOCKET_TIMEOUT_GRACE_MS)
    expect(httpSocketTimeoutMs(-5)).toBe(HTTP_SOCKET_TIMEOUT_GRACE_MS)
    expect(httpSocketTimeoutMs(Number.MAX_SAFE_INTEGER)).toBe(2_147_483_647)
  })
})

describe('streamable-http hanging tool', () => {
  let fixture: HttpMcpFixture | undefined
  let ctx: Context | undefined

  afterEach(async () => {
    if (ctx) await ctx.fiber.dispose()
    if (fixture) await fixture.close()
    ctx = undefined
    fixture = undefined
  })

  it('releases the server socket at toolCallTimeoutMs, not the 300 s Undici default', async () => {
    let slowCall: SlowCall | undefined
    const disconnected = vi.fn()
    fixture = await startHttpMcpFixture({
      onSlowCall: (call) => {
        slowCall = call
        void call.disconnected.then(disconnected)
      },
    })

    const toolCallTimeoutMs = 1_200
    ctx = await mountRegistry()
    const config: Config = {
      transport: 'streamable-http',
      serverName: 'slow',
      url: fixture.url,
      headers: {},
      toolCallTimeoutMs,
      failOnStartupError: true,
      reconnect: { enabled: false, initialDelayMs: 500, maxDelayMs: 30_000, maxAttempts: 1 },
    }
    await apply(ctx, config)
    await vi.waitFor(() => {
      expect(ctx?.tools.get('mcp__slow__slow')).toBeDefined()
    }, { timeout: 10_000 })

    const signal = new AbortController().signal
    const result = await ctx!.tools.execute({
      signal,
      callId: ToolCallId('http-timeout-1'),
      name: 'mcp__slow__slow',
      arguments: {},
    })
    // The tool runtime surfaces the SDK's -32001 request timeout as an error
    // result rather than throwing.
    expect(result.isError).toBe(true)
    expect(JSON.stringify(result.content)).toContain('Request timed out')

    expect(slowCall).toBeDefined()
    // The MCP request timeout fires first (clear SDK error); one grace second
    // later the dispatcher must close the socket the SDK abandoned. Without the
    // fix this disconnect does not arrive until Undici's 300 s default.
    await expect(slowCall!.disconnected).resolves.toBeUndefined()
    expect(disconnected).toHaveBeenCalledTimes(1)
  }, 20_000)
})