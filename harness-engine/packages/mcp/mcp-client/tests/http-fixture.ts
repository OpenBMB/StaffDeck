/** Keyless stateless Streamable HTTP MCP fixture for integration tests. */

import { createServer, type IncomingMessage, type ServerResponse } from 'node:http'
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js'
import type { Transport } from '@modelcontextprotocol/sdk/shared/transport.js'

/** Result of one hanging `slow` tool call, including its socket state. */
export interface SlowCall {
  /** Resolves when the client drops the TCP connection before any response. */
  disconnected: Promise<void>
  /** Resolve to unblock the tool handler and finish the response normally. */
  finish: () => void
}

export interface HttpMcpFixtureOptions {
  /**
   * Register a `slow` tool that writes no response until `finish()` runs. The
   * returned call settles `disconnected` when the client abandons the socket.
   */
  onSlowCall?: (call: SlowCall) => void
}

/** Running HTTP fixture and the request headers it observed. */
export interface HttpMcpFixture {
  url: string
  authorization: Array<string | undefined>
  close: () => Promise<void>
}

/** Start a local stateless MCP endpoint exposing a `ping` tool (and optional `slow`). */
export async function startHttpMcpFixture(options: HttpMcpFixtureOptions = {}): Promise<HttpMcpFixture> {
  const authorization: Array<string | undefined> = []
  const handleRequest = async (request: IncomingMessage, response: ServerResponse): Promise<void> => {
    authorization.push(request.headers.authorization)
    const mcp = new McpServer(
      { name: 'http-fixture', version: '1.0.0' },
      { capabilities: { tools: {} } },
    )
    mcp.registerTool('ping', { description: 'Replies pong.', inputSchema: {} }, async () => ({
      content: [{ type: 'text', text: 'pong' }],
    }))
    if (options.onSlowCall) {
      mcp.registerTool('slow', { description: 'Hangs until the test finishes or drops the call.', inputSchema: {} }, () => {
        const finished: PromiseWithResolvers<void> = Promise.withResolvers()
        const disconnected: PromiseWithResolvers<void> = Promise.withResolvers()
        options.onSlowCall?.({ finish: finished.resolve, disconnected: disconnected.promise })
        // A half-close or full socket drop from the client settles the wait.
        // Wrap the resolver: Node invokes 'close' with a hadError boolean.
        request.socket.once('close', () => disconnected.resolve())
        return Promise.race([
          finished.promise.then(() => ({ content: [{ type: 'text', text: 'done' }] })),
          disconnected.promise.then(() => new Promise<never>(() => { /* never respond: the client is gone */ })),
        ])
      })
    }
    const transport = new StreamableHTTPServerTransport({})
    response.on('close', () => {
      void transport.close()
      void mcp.close()
    })
    await mcp.connect(transport as Transport)
    await transport.handleRequest(request, response)
  }
  const server = createServer((request, response) => {
    handleRequest(request, response).catch((error: unknown) => {
      response.writeHead(500).end(String(error))
    })
  })
  const listening: PromiseWithResolvers<void> = Promise.withResolvers()
  server.listen(0, '127.0.0.1', listening.resolve)
  await listening.promise
  const address = server.address()
  if (address === null || typeof address === 'string') throw new Error('HTTP MCP fixture has no TCP address')
  return {
    url: `http://127.0.0.1:${address.port}/mcp`,
    authorization,
    close: () => new Promise<void>((resolve, reject) => {
      server.close((error) => { if (error === undefined) resolve(); else reject(error) })
    }),
  }
}