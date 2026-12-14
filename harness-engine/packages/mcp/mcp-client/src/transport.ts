/**
 * Transport factory: creates the appropriate MCP transport based on the
 * plugin's resolved config. Stdio spawns a child process (with credential
 * scrubbing); Streamable HTTP connects to a URL through a transport-owned
 * Undici dispatcher whose socket timeouts follow `toolCallTimeoutMs`.
 *
 * @module
 */

import type { FetchLike, Transport } from '@modelcontextprotocol/sdk/shared/transport.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import { Agent, fetch as undiciFetch, type RequestInit as UndiciRequestInit } from 'undici'
import { scrubbedParentEnv } from '@deepseek-ai/dsh-subprocess'
import { MAX_TIMER_DELAY_MS } from '@deepseek-ai/dsh-timeout'
import type { Config } from './index.ts'

/**
 * Extra time the HTTP socket stays open past `toolCallTimeoutMs`, so the MCP
 * request timeout reports first and the socket deadline only releases the
 * request the SDK abandoned (it does not abort a timed-out request's fetch).
 */
export const HTTP_SOCKET_TIMEOUT_GRACE_MS = 1_000

/**
 * The subprocess seam's scrubbed parent env (credential-shaped and stale
 * `DSH_*` names dropped), plus the spec's explicit env. The MCP SDK owns the
 * actual spawn, so this transport shares the scrub definition rather than the
 * spawn path.
 */
function buildChildEnv(extra: Record<string, string>): Record<string, string> {
  return { ...scrubbedParentEnv(), ...extra }
}

/**
 * Socket timeout for one Streamable HTTP generation. A stateless JSON-response
 * server sends response headers only after the tool finishes, so Undici's
 * 300-second `headersTimeout`/`bodyTimeout` defaults would fail every longer
 * call as `fetch failed` before the configured tool-call timeout.
 *
 * @param toolCallTimeoutMs - Configured per-call MCP timeout.
 * @returns Socket timeout in whole milliseconds (Undici rejects fractions):
 *   the call timeout rounded up, plus the grace margin, clamped to the timer
 *   ceiling.
 */
export function httpSocketTimeoutMs(toolCallTimeoutMs: number): number {
  const requested = Math.ceil(Math.max(toolCallTimeoutMs, 0)) + HTTP_SOCKET_TIMEOUT_GRACE_MS
  return Math.min(requested, MAX_TIMER_DELAY_MS)
}

/** Streamable HTTP transport that owns its dispatcher and destroys it on close. */
class DispatcherOwningHttpTransport extends StreamableHTTPClientTransport {
  readonly #dispatcher: Agent

  constructor(url: URL, headers: Record<string, string>, dispatcher: Agent) {
    // Undici's Response is the same Fetch shape the SDK reads; the cast only
    // bridges the global and package declaration sets.
    const fetchViaDispatcher: FetchLike = (input, init) =>
      undiciFetch(input, { ...init, dispatcher } as UndiciRequestInit) as unknown as Promise<Response>
    super(url, { requestInit: { headers }, fetch: fetchViaDispatcher })
    this.#dispatcher = dispatcher
  }

  override async close(): Promise<void> {
    try {
      await super.close()
    } finally {
      await this.#dispatcher.destroy()
    }
  }
}

/**
 * Create an MCP transport from the resolved plugin config.
 *
 * @param config - Resolved plugin config discriminated on `transport`.
 * @returns A connected-ready MCP Transport (stdio or Streamable HTTP).
 */
export function createTransport(config: Config): Transport {
  switch (config.transport) {
    case 'stdio':
      return new StdioClientTransport({
        command: config.command,
        args: config.args,
        env: buildChildEnv(config.env),
        cwd: config.cwd,
      })
    case 'streamable-http': {
      const timeout = httpSocketTimeoutMs(config.toolCallTimeoutMs)
      const dispatcher = new Agent({ headersTimeout: timeout, bodyTimeout: timeout })
      // The MCP SDK's StreamableHTTPClientTransport has optional callback
      // properties typed without `| undefined` (exactOptionalPropertyTypes
      // mismatch with the Transport interface); the SDK constructed the
      // object, so the cast records only that widening.
      return new DispatcherOwningHttpTransport(new URL(config.url), config.headers, dispatcher) as Transport
    }
  }
}