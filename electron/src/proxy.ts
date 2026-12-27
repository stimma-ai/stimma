/**
 * Localhost proxy — the single origin the renderer ever talks to.
 *
 * The renderer is pointed at http://127.0.0.1:<proxy port> and never learns
 * whether it is driving the local Python backend or a remote device: main
 * owns that choice and re-points the target underneath it. Three things fall
 * out of that, and they are the reason this exists:
 *
 *   1. Media URLs never change. /api/db/{db_guid}/... is loaded by <img> and
 *      <video>, which cannot set headers, so remote auth has to be injected
 *      somewhere the renderer isn't. Doing it here keeps the thumbnail HTTP
 *      cache intact — a signed query token would bust it on every rotation.
 *   2. Switching device is not an origin change, so the renderer's API config
 *      singletons and the backend's CORS allowlist both stay untouched.
 *   3. The port is stable across launches. The Python backend binds an
 *      ephemeral port, so today every launch produces a new origin and starts
 *      with a cold Chromium disk cache; a stable proxy port fixes that for
 *      local use, independent of multi-device.
 *
 * Binds 127.0.0.1 only. This is an auth boundary once remote targets carry
 * credentials: anything that can reach this port can reach the active device.
 */

import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import net from 'node:net'
import path from 'node:path'
import type stream from 'node:stream'
import tls from 'node:tls'
import zlib from 'node:zlib'
import { log } from './log.ts'
import {
  SurgicalMediaCache,
  parseCacheableMediaRequest,
  type CacheWriteToken,
  type ParsedMediaCacheKey,
} from './mediaCache.ts'

/** Where the proxy currently forwards. Null = nothing to talk to yet. */
export interface ProxyTarget {
  host: string
  port: number
  /** Remote devices are HTTPS; the local backend is plain loopback HTTP. */
  tls?: boolean
  /**
   * SHA-256 of the peer's certificate DER, from the account device registry.
   * Because the registry is per-account and authenticated, matching against
   * it is real pinning rather than trust-on-first-use — a LAN attacker
   * cannot substitute a certificate we would accept.
   */
  certFingerprint?: string
  /** Session credential injected on every request, including <img> loads. */
  session?: string
}

// Hop-by-hop headers are per-connection and must not be forwarded (RFC 9110
// 7.6.1). 'connection' itself also names additional per-connection headers,
// which we drop as well.
const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
])

// Our own pool rather than http.globalAgent: a thumbnail grid opens many
// requests in a burst and should not pay TCP setup on each, and owning the
// agent means stopProxy() can actually tear the connections down.
/**
 * Idle pooled sockets die before the server's keep-alive window does.
 *
 * uvicorn closes a connection idle for 5s. A pooled socket the server has
 * just closed looks fine until the first byte is written, and then the
 * request dies with "socket hang up" — and the renderer's bursts (a page of
 * thumbnails, a fan of preflights) reuse a whole batch of them at once. Two
 * such failures inside four seconds read as a dead route and the proxy
 * fails over to the very same address. Dropping idle sockets at 3s means a
 * burst after a pause opens fresh connections instead. LIFO reuse keeps
 * the pool on its youngest sockets for the same reason.
 */
const FREE_SOCKET_TTL_MS = 3000
const POOL: http.AgentOptions = { keepAlive: true, maxSockets: 64, scheduling: 'lifo' }

function keepSocketAliveForIdleTtl(socket: stream.Duplex): void {
  // AgentOptions.timeout is an inactivity timeout for *active* sockets too.
  // Prompt/LLM endpoints routinely take longer than this TTL without sending
  // response bytes, so apply the timeout only after the socket enters the
  // free pool and clear it as soon as the socket is assigned again.
  ;(socket as net.Socket).setTimeout(FREE_SOCKET_TTL_MS)
}

function reuseIdleSocket(socket: stream.Duplex): void {
  ;(socket as net.Socket).setTimeout(0)
}

class IdleTtlAgent extends http.Agent {
  override keepSocketAlive(socket: stream.Duplex): boolean {
    // Node returns a boolean here; @types/node currently declares void.
    // Narrow the actual result so Node can still reject an unsafe idle socket.
    const keep: unknown = super.keepSocketAlive(socket)
    if (keep === true) keepSocketAliveForIdleTtl(socket)
    return keep === true
  }

  override reuseSocket(socket: stream.Duplex, req: http.ClientRequest): void {
    reuseIdleSocket(socket)
    super.reuseSocket(socket, req)
  }
}

const agent = new IdleTtlAgent(POOL)

/**
 * Verify a peer certificate against a pinned SHA-256 of its DER.
 * Exported for tests: this is the one check standing between a remote
 * session and a man-in-the-middle.
 */
export function fingerprintMatches(der: Buffer, expected: string): boolean {
  const actual = crypto.createHash('sha256').update(der).digest('hex')
  // Constant-time: the fingerprint is public, but the habit is cheap and the
  // comparison is not on a hot path.
  const a = Buffer.from(actual)
  const b = Buffer.from(expected.toLowerCase())
  return a.length === b.length && crypto.timingSafeEqual(a, b)
}

type ConnectionCallback = (err: Error | null, socket: stream.Duplex) => void

/**
 * A socket factory that trusts exactly one certificate.
 *
 * CA verification is deliberately off: the certificate is self-signed by the
 * serving device, so there is no chain to check. Trust comes entirely from
 * the pinned fingerprint, which is strictly stronger here than the public CA
 * system would be for a LAN address.
 *
 * The check lives in `createConnection`, not `checkServerIdentity`: Node only
 * consults the latter once chain verification has PASSED, and with
 * `rejectUnauthorized: false` a self-signed peer never gets that far — the
 * callback is skipped and the socket is accepted. So the pin is enforced on
 * `secureConnect`, and the socket is handed to the HTTP layer only after the
 * fingerprint matches. Nothing is written to it before then.
 *
 * Returned in the shape http.Agent#createConnection / request.createConnection
 * expect, so one implementation covers the proxy pool, upgrades, and the
 * one-off device calls in devices.ts.
 */
/** Ordinary bound on TCP connect plus TLS handshake to a device. */
export const CONNECT_TIMEOUT_MS = 10_000

export function pinnedConnection(expectedFingerprint: string, connectTimeoutMs: number = CONNECT_TIMEOUT_MS) {
  return function createConnection(
    options: http.ClientRequestArgs,
    callback?: ConnectionCallback,
  ): undefined {
    const tlsOptions = options as tls.ConnectionOptions
    // RFC 6066 forbids an IP literal as SNI; Node warns and ignores it, and
    // LAN/tailnet routes are mostly IPs, so only send a real name.
    const servername =
      typeof tlsOptions.servername === 'string' && !net.isIP(tlsOptions.servername)
        ? tlsOptions.servername
        : undefined
    const socket = tls.connect({ ...tlsOptions, servername, rejectUnauthorized: false })

    let settled = false
    const fail = (err: Error) => {
      if (settled) return
      settled = true
      socket.destroy()
      callback?.(err, socket)
    }
    socket.once('error', fail)
    // The request has no socket until this callback hands it one, so any
    // timeout the caller sets on the request cannot cover connecting. A
    // route that blackholes SYNs (a laptop that went to sleep on a Wi-Fi
    // address it still advertises) would otherwise sit in the kernel's
    // connect retry for two minutes. Bound it here, then hand over an idle
    // socket with no timeout — media streams must not be cut short.
    socket.setTimeout(connectTimeoutMs, () => fail(connectTimeoutError()))
    socket.once('secureConnect', () => {
      socket.setTimeout(0)
      if (settled) return
      if (!expectedFingerprint) {
        fail(new Error('no pinned fingerprint for target'))
        return
      }
      const cert = socket.getPeerCertificate()
      if (!cert?.raw || !fingerprintMatches(cert.raw, expectedFingerprint)) {
        fail(new Error('certificate fingerprint mismatch'))
        return
      }
      settled = true
      socket.removeListener('error', fail)
      callback?.(null, socket)
    })
    return undefined
  }
}

/** Pooled HTTPS agent whose every socket goes through `pinnedConnection`. */
class PinnedAgent extends https.Agent {
  private readonly connect: ReturnType<typeof pinnedConnection>

  constructor(fingerprint: string) {
    super(POOL)
    this.connect = pinnedConnection(fingerprint)
  }

  override createConnection(options: http.ClientRequestArgs, callback?: ConnectionCallback): undefined {
    return this.connect(options, callback)
  }

  override keepSocketAlive(socket: stream.Duplex): boolean {
    const keep: unknown = super.keepSocketAlive(socket)
    if (keep === true) keepSocketAliveForIdleTtl(socket)
    return keep === true
  }

  override reuseSocket(socket: stream.Duplex, req: http.ClientRequest): void {
    reuseIdleSocket(socket)
    super.reuseSocket(socket, req)
  }
}

/** Rebuilt whenever the target changes, so a stale pin can never be reused. */
let tlsAgent: https.Agent | null = null

function transportFor(target: ProxyTarget) {
  if (!target.tls) return { mod: http, agent }
  if (!tlsAgent) tlsAgent = new PinnedAgent(target.certFingerprint ?? '')
  return { mod: https, agent: tlsAgent }
}

let server: http.Server | null = null
let mediaServer: http.Server | null = null
// Spliced websocket pairs. Upgrade sockets detach from the agent, so nothing
// else tracks them — and they MUST be dropped when the target changes, or a
// socket bound to the previous device would outlive a switch.
const upgrades = new Set<net.Socket>()
let listenPort: number | null = null
let mediaListenPort: number | null = null
let ready: Promise<number> | null = null
let target: ProxyTarget | null = null
let mediaCache: SurgicalMediaCache | null = null
// Only serve/store disk-cached media for dbGuids confirmed open (no PIN) in the
// current proxy session. Starts empty on startup and clears on target switch.
const authorizedOpenDbGuids = new Set<string>()
let portFilePath = ''
let onUpstreamFailure: ((failedTarget: ProxyTarget) => void) | null = null
let onSessionInvalid: ((failedTarget: ProxyTarget) => void) | null = null
let recentFailures: number[] = []

export function evictProxyMediaCacheHashes(dbGuid: string, hashes: Iterable<string>): number {
  return mediaCache?.evictHashes(dbGuid, hashes) ?? 0
}

export function invalidateProxyMediaCacheWrites(dbGuid: string): void {
  mediaCache?.invalidatePendingWrites(dbGuid)
}

export function listProxyMediaCacheHashes(dbGuid: string): string[] {
  return mediaCache?.listCachedHashes(dbGuid) ?? []
}

export function clearProxyMediaCache(dbGuid?: string): void {
  if (dbGuid !== undefined) {
    authorizedOpenDbGuids.delete(dbGuid)
  } else {
    authorizedOpenDbGuids.clear()
  }
  mediaCache?.clear(dbGuid)
}

export function syncProxyMediaCacheProfileStates(
  states: ReadonlyArray<{ dbGuid: string; hasPin: boolean }>,
): void {
  for (const state of states) {
    if (!state || typeof state.dbGuid !== 'string' || !state.dbGuid) continue
    if (state.hasPin) {
      authorizedOpenDbGuids.delete(state.dbGuid)
      mediaCache?.clear(state.dbGuid)
    } else {
      authorizedOpenDbGuids.add(state.dbGuid)
    }
  }
}

const CONNECT_TIMEOUT_MESSAGE = 'upstream connect timeout'
function connectTimeoutError(): Error {
  return new Error(CONNECT_TIMEOUT_MESSAGE)
}

/**
 * Whether the failure happened before any byte reached the device: the
 * address itself is not answering. One of these is already conclusive — a
 * cancelled request or a torn-down websocket never looks like this.
 */
function isConnectFailure(err: unknown): boolean {
  const code = (err as NodeJS.ErrnoException | null)?.code
  if (code === 'ECONNREFUSED' || code === 'EHOSTUNREACH' || code === 'ENETUNREACH' || code === 'ETIMEDOUT') return true
  return (err as Error | null)?.message === CONNECT_TIMEOUT_MESSAGE
}

/**
 * Report a dead active route after more than one connection-level failure.
 * One cancelled request or websocket is ordinary renderer lifecycle; two
 * failures close together are strong evidence that the route itself died.
 */
export function setProxyFailureListener(fn: (failedTarget: ProxyTarget) => void): void {
  onUpstreamFailure = fn
}

export function setProxySessionInvalidListener(fn: (failedTarget: ProxyTarget) => void): void {
  onSessionInvalid = fn
}

function reportUpstreamSuccess(): void {
  recentFailures = []
}

function reportUpstreamFailure(failedTarget: ProxyTarget, err?: unknown): void {
  if (target !== failedTarget || !failedTarget.tls) return
  if (err !== undefined && isConnectFailure(err)) {
    recentFailures = []
    onUpstreamFailure?.(failedTarget)
    return
  }
  const now = Date.now()
  recentFailures = [...recentFailures.filter((at) => now - at < 4000), now]
  if (recentFailures.length < 2) return
  recentFailures = []
  onUpstreamFailure?.(failedTarget)
}

/** Bound connection establishment without imposing an idle timeout on media. */
function boundConnectionEstablishment(req: http.ClientRequest): void {
  req.once('socket', (socket) => {
    if (!(socket as net.Socket).connecting) return
    socket.setTimeout(10000, () => socket.destroy(new Error('upstream connect timeout')))
    const connected = () => socket.setTimeout(0)
    if (socket instanceof tls.TLSSocket) socket.once('secureConnect', connected)
    else socket.once('connect', connected)
  })
}

export function getProxyPort(): number | null {
  return listenPort
}

/**
 * Secondary loopback port dedicated to bulk media (thumbnails, images, video
 * streams, MSE segments). Chromium caps HTTP/1.1 at 6 connections per origin;
 * separating bulk media onto a second loopback port keeps interactive JSON API
 * calls on their own 6-connection pool while sharing one SurgicalMediaCache
 * and upstream agent inside main.
 */
export function getProxyMediaPort(): number | null {
  return mediaListenPort
}

/** Resolves once the proxy is bound. Callers need the port, not the ordering. */
export function waitForProxyPort(): Promise<number> {
  if (!ready) throw new Error('Proxy not started')
  return ready
}

export function getProxyTarget(): ProxyTarget | null {
  return target
}

/**
 * Point the proxy at a backend. Safe to call before or after start; requests
 * arriving with no target get a 503 so the renderer can render a connecting
 * state instead of a hard failure.
 */
export function setProxyTarget(next: ProxyTarget | null): void {
  const changed =
    target?.host !== next?.host ||
    target?.port !== next?.port ||
    target?.session !== next?.session ||
    target?.certFingerprint !== next?.certFingerprint
  target = next
  if (changed) {
    recentFailures = []
    authorizedOpenDbGuids.clear()
    dropUpgrades()
    tlsAgent?.destroy()
    tlsAgent = null
  }
  log.info('proxy', next ? `Target set via ${next.tls ? 'tls' : 'tcp'}` : 'Target cleared')
}

function dropUpgrades(): void {
  for (const socket of upgrades) socket.destroy()
  upgrades.clear()
}

/**
 * Drop hop-by-hop headers and anything named by Connection. Applied in both
 * directions: request headers going upstream and response headers coming
 * back, since each hop negotiates its own connection semantics.
 */
function stripHopByHop(headers: http.IncomingHttpHeaders): http.OutgoingHttpHeaders {
  const connectionTokens = new Set(
    String(headers.connection ?? '')
      .split(',')
      .map((token) => token.trim().toLowerCase())
      .filter(Boolean),
  )

  const out: http.OutgoingHttpHeaders = {}
  for (const [name, value] of Object.entries(headers)) {
    const lower = name.toLowerCase()
    if (HOP_BY_HOP.has(lower) || connectionTokens.has(lower)) continue
    if (value !== undefined) out[name] = value
  }
  return out
}

/**
 * Carries the device session on remote hops. A named header rather than
 * Authorization so a caller's own bearer survives: an MCP assistant on this
 * machine is told to use this proxy as its server URL and authenticates with
 * its connection key, which the device — not the proxy — checks.
 */
export const DEVICE_SESSION_HEADER = 'x-stimma-device-session'

/**
 * A request URL fit for the log. WebSocket and <img> requests carry the
 * profile PIN in the query (browsers cannot set headers on them), and
 * package covers in the path (/pin/<hex>/).
 */
export function loggableUrl(url: string | undefined): string {
  return (url ?? '').replace(/([?&]pin=|\/pin\/)[^&#/?]*/gi, '$1[redacted]')
}

/**
 * Strip hop-by-hop headers and anything named by Connection, then re-point
 * Host at the upstream. Everything else (Range, X-Profile-ID, X-Profile-PIN,
 * Origin, Authorization, conditional-request headers) passes through untouched.
 */
export function forwardHeaders(
  headers: http.IncomingHttpHeaders,
  upstream: ProxyTarget,
): http.OutgoingHttpHeaders {
  const out = stripHopByHop(headers)
  // The device needs the address callers actually use (this proxy) when it
  // hands out URLs, e.g. MCP download links; its own Host is loopback there.
  if (headers.host) out['x-forwarded-host'] = headers.host
  out.host = `${upstream.host}:${upstream.port}`
  // The renderer never holds this. Injecting it here is the whole reason the
  // proxy exists: <img> and <video> cannot set headers, so remote media would
  // otherwise be unauthenticated or need a cache-busting query token.
  if (upstream.session) {
    out[DEVICE_SESSION_HEADER] = upstream.session
    // Devices predating the named header read the session from Authorization.
    // Fill it in only when the caller sent no bearer of its own.
    if (!out.authorization) out.authorization = `Bearer ${upstream.session}`
  }
  return out
}

/**
 * Responses the proxy generates itself never reach the backend's CORS
 * middleware, so they carry their own headers. Without this the renderer
 * sees an opaque CORS failure instead of the status, and cannot tell
 * "connecting" from "broken".
 */
function corsHeadersFor(req: http.IncomingMessage): Record<string, string> {
  const origin = req.headers.origin
  if (!origin) return {}
  return {
    'access-control-allow-origin': origin,
    'access-control-allow-credentials': 'true',
    'access-control-allow-headers': '*',
    'access-control-allow-methods': '*',
  }
}

function unavailable(req: http.IncomingMessage, res: http.ServerResponse): void {
  // Chromium treats a failed CORS preflight as a network error, then may not
  // retry the actual request after the backend has finished booting. Accept
  // the preflight locally while there is no target so the following GET can
  // receive a retryable 503 instead.
  if (req.method === 'OPTIONS') {
    res.writeHead(204, corsHeadersFor(req))
    res.end()
    return
  }
  res.writeHead(503, { 'content-type': 'application/json', ...corsHeadersFor(req) })
  res.end(JSON.stringify({ detail: 'No active device' }))
}

/** Can be replayed verbatim: nothing was streamed from the renderer. */
function isBodiless(method: string | undefined): boolean {
  return method === 'GET' || method === 'HEAD' || method === 'OPTIONS'
}

/**
 * A pooled socket that upstream closed while it sat idle fails on first use
 * with ECONNRESET / "socket hang up". Node flags such sockets as reused, and
 * the fix it recommends is to retry once on a fresh connection. That is a
 * pool artefact, not evidence about the route, so it is neither reported as
 * a failure nor surfaced to the renderer when the request can be replayed.
 */
function isStalePooledSocket(proxied: http.ClientRequest, err: unknown): boolean {
  if (!proxied.reusedSocket) return false
  const code = (err as NodeJS.ErrnoException | null)?.code
  return code === 'ECONNRESET' || (err as Error | null)?.message === 'socket hang up'
}

/**
 * The proxy listens on loopback only, but a web page can still reach it by
 * DNS rebinding (its own hostname resolving to 127.0.0.1). Such requests
 * carry the page's hostname as Host; only this listener's own address passes.
 */
export function isProxyHost(host: string | undefined): boolean {
  if (!host || listenPort === null) return false
  const value = host.trim().toLowerCase()
  if (value === `127.0.0.1:${listenPort}` || value === `localhost:${listenPort}`) return true
  if (mediaListenPort !== null && (value === `127.0.0.1:${mediaListenPort}` || value === `localhost:${mediaListenPort}`)) {
    return true
  }
  return false
}

const DB_GUID_PATH_RE = /^\/api\/db\/([a-zA-Z0-9_-]{1,128})\//
const PROFILE_PIN_PATCH_PATH_RE = /^\/api\/profiles\/[^/]+\/pin$/
const MAX_PROFILE_INSPECT_BYTES = 1024 * 1024

function extractPathname(rawUrl: string | undefined): string {
  if (!rawUrl) return ''
  try {
    return new URL(rawUrl, 'http://127.0.0.1').pathname
  } catch {
    return ''
  }
}

function extractDbGuidFromPath(pathname: string): string | null {
  const match = DB_GUID_PATH_RE.exec(pathname)
  return match ? match[1] : null
}

function decodeJsonResponse(rawBody: Buffer, contentEncoding: string | string[] | undefined): unknown {
  const encoding = (Array.isArray(contentEncoding) ? contentEncoding[0] : contentEncoding)
    ?.trim()
    .toLowerCase()
  let decoded = rawBody
  if (encoding === 'gzip') {
    decoded = zlib.gunzipSync(rawBody)
  } else if (encoding === 'br') {
    decoded = zlib.brotliDecompressSync(rawBody)
  } else if (encoding === 'deflate') {
    decoded = zlib.inflateSync(rawBody)
  } else if (encoding && encoding !== 'identity') {
    throw new Error(`Unsupported content-encoding: ${encoding}`)
  }
  return JSON.parse(decoded.toString('utf8'))
}

function applyObservedProfilesPayload(payload: unknown): void {
  if (!payload || typeof payload !== 'object') return
  const profiles = (payload as { profiles?: unknown }).profiles
  if (!Array.isArray(profiles)) return
  const states: Array<{ dbGuid: string; hasPin: boolean }> = []
  for (const item of profiles) {
    if (!item || typeof item !== 'object') continue
    const dbGuid = (item as { db_guid?: unknown }).db_guid
    const hasPin = (item as { has_pin?: unknown }).has_pin
    if (typeof dbGuid === 'string' && dbGuid.length > 0 && typeof hasPin === 'boolean') {
      states.push({ dbGuid, hasPin })
    }
  }
  syncProxyMediaCacheProfileStates(states)
}

function applyObservedPinPatchPayload(payload: unknown): void {
  if (payload && typeof payload === 'object') {
    const dbGuid = (payload as { db_guid?: unknown }).db_guid
    const hasPin = (payload as { has_pin?: unknown }).has_pin
    if (typeof dbGuid === 'string' && dbGuid.length > 0 && typeof hasPin === 'boolean') {
      if (hasPin) {
        clearProxyMediaCache(dbGuid)
      } else {
        authorizedOpenDbGuids.add(dbGuid)
      }
      return
    }
  }
  // Fail closed if the response did not identify the target profile's db_guid/has_pin.
  clearProxyMediaCache()
}

function handleRequest(req: http.IncomingMessage, res: http.ServerResponse): void {
  if (!isProxyHost(req.headers.host)) {
    res.writeHead(421, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ detail: 'Invalid host' }))
    return
  }
  const upstream = target
  if (!upstream) {
    unavailable(req, res)
    return
  }

  const cacheKey = mediaCache ? parseCacheableMediaRequest(req.url, req.method, req.headers) : null
  if (cacheKey && mediaCache && authorizedOpenDbGuids.has(cacheKey.dbGuid)) {
    const cached = mediaCache.get(cacheKey)
    if (cached) {
      res.writeHead(cached.statusCode, {
        ...cached.headers,
        ...corsHeadersFor(req),
        'cache-control': 'no-store',
        'x-stimma-media-cache': 'HIT',
      })
      res.end(cached.body)
      return
    }
  }

  const writeToken = cacheKey && mediaCache ? mediaCache.beginWrite(cacheKey) : null
  forwardRequest(req, res, upstream, isBodiless(req.method), cacheKey, writeToken)
}

function forwardRequest(
  req: http.IncomingMessage,
  res: http.ServerResponse,
  upstream: ProxyTarget,
  retryable: boolean,
  cacheKey: ParsedMediaCacheKey | null = null,
  writeToken: CacheWriteToken | null = null,
): void {
  const pathname = extractPathname(req.url)
  const requestDbGuid = extractDbGuidFromPath(pathname)
  const isProfilesList = req.method === 'GET' && pathname === '/api/profiles'
  const isProfilePinPatch = req.method === 'PATCH' && PROFILE_PIN_PATCH_PATH_RE.test(pathname)
  const transport = transportFor(upstream)
  const proxied = transport.mod.request(
    {
      host: upstream.host,
      port: upstream.port,
      method: req.method,
      path: req.url,
      headers: forwardHeaders(req.headers, upstream),
      agent: transport.agent,
    },
    (upstreamRes) => {
      if (upstream.tls && upstreamRes.headers['x-stimma-session-invalid'] === '1') {
        onSessionInvalid?.(upstream)
      }
      reportUpstreamSuccess()
      const statusCode = upstreamRes.statusCode ?? 502

      // Any PIN/auth denial on a profile-scoped route immediately revokes open
      // cache authorization and wipes cached bytes for that database.
      if (requestDbGuid && (statusCode === 401 || statusCode === 403)) {
        clearProxyMediaCache(requestDbGuid)
      }

      // Status verbatim: 206/416 for ranged media and 304 for conditional
      // thumbnail requests have to survive the hop intact. Headers too, minus
      // the per-connection ones — Node frames this hop itself.
      const outHeaders = stripHopByHop(upstreamRes.headers)

      // Advertise the dedicated media origin on health checks so the renderer
      // can route bulk media onto a separate HTTP/1.1 connection pool without
      // adding a new IPC method.
      if (mediaListenPort !== null && req.method === 'GET' && pathname === '/') {
        outHeaders['x-stimma-media-origin'] = `http://127.0.0.1:${mediaListenPort}`
        const existingExpose = outHeaders['access-control-expose-headers']
        const exposeList = Array.isArray(existingExpose)
          ? existingExpose.join(', ')
          : String(existingExpose ?? '')
        if (!exposeList.toLowerCase().includes('x-stimma-media-origin')) {
          outHeaders['access-control-expose-headers'] = exposeList
            ? `${exposeList}, x-stimma-media-origin`
            : 'x-stimma-media-origin'
        }
      }

      // Observe PIN mutations and profile listings BEFORE finishing the
      // response to the caller so subsequent media requests immediately see the
      // updated authorization state and evicted cache.
      if (statusCode === 200 && (isProfilePinPatch || isProfilesList)) {
        const chunks: Buffer[] = []
        let total = 0
        let overflowed = false
        let sent = false

        const flushStreamed = () => {
          if (sent) return
          sent = true
          if (isProfilePinPatch) clearProxyMediaCache()
          res.writeHead(statusCode, outHeaders)
          for (const buf of chunks) res.write(buf)
          chunks.length = 0
        }

        upstreamRes.on('data', (chunk: Buffer | string) => {
          const buf = typeof chunk === 'string' ? Buffer.from(chunk) : chunk
          if (overflowed) {
            res.write(buf)
            return
          }
          total += buf.length
          if (total > MAX_PROFILE_INSPECT_BYTES) {
            overflowed = true
            flushStreamed()
            res.write(buf)
            return
          }
          chunks.push(buf)
        })
        upstreamRes.on('error', () => {
          if (!res.headersSent) {
            res.writeHead(502, { 'content-type': 'application/json', ...corsHeadersFor(req) })
            res.end(JSON.stringify({ detail: 'Upstream read error' }))
          } else {
            res.destroy()
          }
        })
        upstreamRes.on('end', () => {
          if (overflowed) {
            res.end()
            return
          }
          const rawBody = Buffer.concat(chunks, total)
          if (target === upstream) {
            try {
              const payload = decodeJsonResponse(rawBody, upstreamRes.headers['content-encoding'])
              if (isProfilePinPatch) {
                applyObservedPinPatchPayload(payload)
              } else {
                applyObservedProfilesPayload(payload)
              }
            } catch {
              if (isProfilePinPatch) clearProxyMediaCache()
            }
          }
          if (!res.headersSent) {
            res.writeHead(statusCode, outHeaders)
          }
          res.end(rawBody)
        })
        return
      }

      const activeCache = mediaCache
      const profileConfirmedOpen = upstreamRes.headers['x-stimma-profile-open'] === '1'
      const mediaCacheable = upstreamRes.headers['x-stimma-media-cacheable'] === '1'
      const shouldCache =
        cacheKey !== null &&
        activeCache !== null &&
        writeToken !== null &&
        statusCode === 200 &&
        profileConfirmedOpen &&
        mediaCacheable
      if (shouldCache) {
        // Ensure Chromium never duplicates media bytes into its opaque HTTP disk cache.
        outHeaders['cache-control'] = 'no-store'
        const rawLength = upstreamRes.headers['content-length']
        const declaredLength = typeof rawLength === 'string' ? Number(rawLength) : NaN
        const canBuffer = !Number.isFinite(declaredLength) || declaredLength <= activeCache.maxEntryBytes
        if (canBuffer) {
          const chunks: Buffer[] = []
          let total = 0
          let aborted = false
          const abortCapture = () => {
            aborted = true
            chunks.length = 0
          }
          upstreamRes.on('data', (chunk: Buffer | string) => {
            if (aborted) return
            const buf = typeof chunk === 'string' ? Buffer.from(chunk) : chunk
            total += buf.length
            if (total > activeCache.maxEntryBytes) {
              abortCapture()
              return
            }
            chunks.push(buf)
          })
          upstreamRes.on('aborted', abortCapture)
          upstreamRes.on('error', abortCapture)
          res.on('close', () => {
            if (!res.writableFinished) abortCapture()
          })
          upstreamRes.on('end', () => {
            if (aborted || !upstreamRes.complete || total === 0) return
            if (mediaCache !== activeCache || target !== upstream) return
            if (!activeCache.isWriteTokenCurrent(writeToken)) return
            const stored = activeCache.put(
              cacheKey,
              upstreamRes.headers,
              Buffer.concat(chunks, total),
              writeToken,
            )
            if (stored) {
              authorizedOpenDbGuids.add(cacheKey.dbGuid)
            }
          })
        } else if (
          mediaCache === activeCache &&
          target === upstream &&
          activeCache.isWriteTokenCurrent(writeToken)
        ) {
          authorizedOpenDbGuids.add(cacheKey.dbGuid)
        }
      }
      upstreamRes.on('error', () => {
        if (!res.destroyed) res.destroy()
      })
      res.writeHead(statusCode, outHeaders)
      upstreamRes.pipe(res)
    },
  )
  boundConnectionEstablishment(proxied)

  let clientClosed = false

  proxied.on('error', (err) => {
    // Renderer cancellations destroy `proxied` intentionally; never retry or
    // count them as remote route failures.
    if (clientClosed) return
    if (retryable && !res.headersSent && target === upstream && isStalePooledSocket(proxied, err)) {
      log.info('proxy', `Retrying ${req.method} ${loggableUrl(req.url)} on a fresh connection (pooled socket was closed)`)
      forwardRequest(req, res, upstream, false, cacheKey, writeToken)
      return
    }
    reportUpstreamFailure(upstream, err)
    log.warn('proxy', `Upstream error for ${req.method} ${loggableUrl(req.url)}: ${err}`)
    if (res.headersSent) {
      // Mid-stream: a JSON tail glued onto half an image is worse than a
      // truncated response the renderer can detect.
      res.destroy()
      return
    }
    // See unavailable(): a non-2xx preflight is remembered by Chromium as a
    // CORS failure, which strands renderer startup even once this local
    // backend becomes reachable.
    if (req.method === 'OPTIONS') {
      res.writeHead(204, corsHeadersFor(req))
      res.end()
      return
    }
    res.writeHead(502, { 'content-type': 'application/json', ...corsHeadersFor(req) })
    res.end(JSON.stringify({ detail: 'Upstream unreachable' }))
  })

  // A renderer that cancels (scrubbing a video, leaving a grid) closes its
  // side; stop pulling from upstream rather than draining a stream nobody
  // will read. Guard with !writableFinished so completed keep-alive exchanges
  // never race-destroy a pooled socket.
  res.on('close', () => {
    if (!res.writableFinished) {
      clientClosed = true
      proxied.destroy()
    }
  })

  if (retryable) {
    // No body to stream, so a retry can rebuild the request from scratch.
    proxied.end()
  } else {
    // Piped, never buffered — uploads and large media must stream.
    req.pipe(proxied)
    req.on('error', () => proxied.destroy())
  }
}

/**
 * WebSocket upgrades (/ws). Node gives us the raw client socket; we replay
 * the handshake upstream and splice the two sockets once it succeeds.
 */
function handleUpgrade(req: http.IncomingMessage, socket: net.Socket, head: Buffer): void {
  if (!isProxyHost(req.headers.host)) {
    socket.end('HTTP/1.1 421 Misdirected Request\r\n\r\n')
    return
  }
  const upstream = target
  if (!upstream) {
    socket.end('HTTP/1.1 503 Service Unavailable\r\n\r\n')
    return
  }

  socket.on('error', () => socket.destroy())

  const headers = forwardHeaders(req.headers, upstream)
  // Re-add the two hop-by-hop headers that ARE the upgrade handshake.
  headers.connection = 'Upgrade'
  headers.upgrade = req.headers.upgrade ?? 'websocket'

  // Dialled through the same agent as ordinary requests so the pin applies;
  // Node detaches the socket from the pool once the upgrade completes.
  const transport = transportFor(upstream)
  const proxied = transport.mod.request({
    host: upstream.host,
    port: upstream.port,
    method: req.method,
    path: req.url,
    headers,
    agent: transport.agent,
  })
  boundConnectionEstablishment(proxied)

  proxied.on('upgrade', (upstreamRes, upstreamSocket, upstreamHead) => {
    reportUpstreamSuccess()
    const statusLine = `HTTP/1.1 ${upstreamRes.statusCode} ${upstreamRes.statusMessage}\r\n`
    const rawHeaders = Object.entries(upstreamRes.headers)
      .flatMap(([name, value]) => (Array.isArray(value) ? value.map((v) => [name, v]) : [[name, value]]))
      .map(([name, value]) => `${name}: ${value}\r\n`)
      .join('')
    socket.write(statusLine + rawHeaders + '\r\n')

    // Bytes either side read past the handshake before we spliced.
    if (upstreamHead?.length) socket.write(upstreamHead)
    if (head?.length) upstreamSocket.write(head)

    // A half-open splice leaks both sockets, so either end closing tears the
    // pair down.
    upgrades.add(socket)
    upgrades.add(upstreamSocket)
    const teardown = () => {
      upgrades.delete(socket)
      upgrades.delete(upstreamSocket)
      socket.destroy()
      upstreamSocket.destroy()
    }
    socket.on('close', teardown)
    socket.on('error', teardown)
    upstreamSocket.on('close', () => {
      reportUpstreamFailure(upstream)
      teardown()
    })
    upstreamSocket.on('error', teardown)

    socket.pipe(upstreamSocket)
    upstreamSocket.pipe(socket)
  })

  proxied.on('response', () => {
    // Upstream declined the upgrade.
    socket.end('HTTP/1.1 502 Bad Gateway\r\n\r\n')
  })

  proxied.on('error', (err) => {
    reportUpstreamFailure(upstream, err)
    log.warn('proxy', `Upgrade failed for ${loggableUrl(req.url)}: ${err}`)
    socket.end('HTTP/1.1 502 Bad Gateway\r\n\r\n')
  })

  proxied.end()
}

function readRememberedPort(): number | null {
  try {
    const parsed = JSON.parse(fs.readFileSync(portFilePath, 'utf8'))
    const port = parsed?.port
    return Number.isInteger(port) && port > 1024 && port < 65536 ? port : null
  } catch {
    return null
  }
}

function rememberPort(port: number): void {
  try {
    const tmp = portFilePath + '.tmp'
    fs.writeFileSync(tmp, JSON.stringify({ port }, null, 2))
    fs.renameSync(tmp, portFilePath)
  } catch {
    // Best-effort: a lost port file costs one cold cache, not correctness.
  }
}

function listenOn(srv: http.Server, port: number): Promise<number> {
  return new Promise((resolve, reject) => {
    const onError = (err: NodeJS.ErrnoException) => {
      srv.removeListener('listening', onListening)
      reject(err)
    }
    const onListening = () => {
      srv.removeListener('error', onError)
      const address = srv.address()
      resolve(typeof address === 'object' && address ? address.port : port)
    }
    srv.once('error', onError)
    srv.once('listening', onListening)
    srv.listen(port, '127.0.0.1')
  })
}

/**
 * Start the proxy, preferring the port used last time so the renderer's
 * origin — and therefore Chromium's disk cache — survives a restart. If that
 * port is taken (another sandbox, or unrelated software), fall back to an
 * ephemeral one and remember it instead.
 */
export function startProxy(dataDir: string): Promise<number> {
  if (ready) return ready
  ready = bind(dataDir)
  return ready
}

async function bind(dataDir: string): Promise<number> {
  fs.mkdirSync(dataDir, { recursive: true })
  portFilePath = path.join(dataDir, 'proxy-port.json')
  authorizedOpenDbGuids.clear()
  mediaCache = new SurgicalMediaCache(path.join(dataDir, 'media-cache'))

  server = http.createServer(handleRequest)
  server.on('upgrade', handleUpgrade)

  // Dedicated secondary listener for bulk media so video streams and thumbnail
  // bursts never exhaust the 6 HTTP/1.1 sockets used by interactive API calls.
  // Media uses Cache-Control: no-store + SurgicalMediaCache (keyed by dbGuid
  // and fileHash, not port), so an ephemeral port has zero cache cost.
  mediaServer = http.createServer(handleRequest)
  try {
    mediaListenPort = await listenOn(mediaServer, 0)
    log.info('proxy', `Media listener on 127.0.0.1:${mediaListenPort}`)
  } catch (err) {
    log.warn('proxy', `Media listener unavailable (${err}); sharing primary port`)
    mediaServer = null
    mediaListenPort = null
  }

  const remembered = readRememberedPort()
  if (remembered !== null) {
    try {
      listenPort = await listenOn(server, remembered)
      log.info('proxy', `Listening on 127.0.0.1:${listenPort} (remembered)`)
      return listenPort
    } catch (err) {
      log.info('proxy', `Remembered port ${remembered} unavailable (${err}); picking a new one`)
    }
  }

  listenPort = await listenOn(server, 0)
  rememberPort(listenPort)
  log.info('proxy', `Listening on 127.0.0.1:${listenPort} (new)`)
  return listenPort
}

export function stopProxy(): void {
  // Keep-alive sockets and spliced websockets would otherwise hold the
  // listener (and the process) open well past close().
  dropUpgrades()
  server?.closeAllConnections()
  server?.close()
  mediaServer?.closeAllConnections()
  mediaServer?.close()
  agent.destroy()
  tlsAgent?.destroy()
  tlsAgent = null
  server = null
  mediaServer = null
  listenPort = null
  mediaListenPort = null
  ready = null
  target = null
  authorizedOpenDbGuids.clear()
  mediaCache = null
  recentFailures = []
  onUpstreamFailure = null
  onSessionInvalid = null
}
