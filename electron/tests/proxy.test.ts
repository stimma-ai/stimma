import assert from 'node:assert/strict'
import test, { afterEach } from 'node:test'
import fs from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import path from 'node:path'
import zlib from 'node:zlib'

import {
  DEVICE_SESSION_HEADER,
  evictProxyMediaCacheHashes,
  forwardHeaders,
  getProxyMediaPort,
  getProxyPort,
  invalidateProxyMediaCacheWrites,
  listProxyMediaCacheHashes,
  loggableUrl,
  setProxyTarget,
  startProxy,
  stopProxy,
} from '../src/proxy.ts'
import { makeScratchDir } from './scratch.mjs'

const scratchCleanups = new Set<() => void>()

function tmpDir(): string {
  const scratch = makeScratchDir('proxy-test-')
  scratchCleanups.add(scratch.cleanup)
  return scratch.dir
}

afterEach(() => {
  stopProxy()
  for (const cleanup of scratchCleanups) cleanup()
  scratchCleanups.clear()
})

interface Upstream {
  port: number
  server: http.Server
  /** Sockets handed off by 'upgrade'; http.Server stops accounting for these. */
  upgraded: Set<net.Socket>
}

/** An upstream that echoes back what the proxy actually sent it. */
function upstream(
  handler: (req: http.IncomingMessage, res: http.ServerResponse) => void,
): Promise<Upstream> {
  const server = http.createServer(handler)
  const upgraded = new Set<net.Socket>()
  server.on('upgrade', (_req, socket) => upgraded.add(socket))
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({ port: (server.address() as net.AddressInfo).port, server, upgraded })
    })
  })
}

/** Shut an upstream down hard, including any sockets it upgraded. */
function closeUpstream(up: Upstream): Promise<void> {
  for (const socket of up.upgraded) socket.destroy()
  up.upgraded.clear()
  return new Promise((resolve) => {
    up.server.closeAllConnections()
    up.server.close(() => resolve())
  })
}

function get(
  port: number,
  reqPath: string,
  headers: Record<string, string> = {},
  method = 'GET',
): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }> {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: reqPath, headers, method }, (res) => {
      let body = ''
      res.setEncoding('utf8')
      res.on('data', (chunk) => (body += chunk))
      res.on('end', () => resolve({ status: res.statusCode!, headers: res.headers, body }))
    })
    req.on('error', reject)
    req.end()
  })
}

test('forwardHeaders drops hop-by-hop headers and re-points Host', () => {
  const out = forwardHeaders(
    {
      host: '127.0.0.1:1111',
      connection: 'keep-alive, x-custom-hop',
      'keep-alive': 'timeout=5',
      'transfer-encoding': 'chunked',
      'x-custom-hop': 'should-be-dropped',
      'x-profile-id': 'profile-abc123',
      range: 'bytes=0-1023',
      origin: 'app://stimma',
    },
    { host: '127.0.0.1', port: 4242 },
  )

  assert.equal(out.host, '127.0.0.1:4242')
  assert.equal(out.connection, undefined)
  assert.equal(out['keep-alive'], undefined)
  assert.equal(out['transfer-encoding'], undefined)
  // Named by Connection, so per-connection too.
  assert.equal(out['x-custom-hop'], undefined)
  // Everything the app depends on survives.
  assert.equal(out['x-profile-id'], 'profile-abc123')
  assert.equal(out.range, 'bytes=0-1023')
  assert.equal(out.origin, 'app://stimma')
})

test('forwardHeaders carries the device session separately and keeps the caller\'s bearer', () => {
  const remote = { host: '10.0.0.5', port: 8443, tls: true, session: 'sess-1' }

  // The renderer sends no bearer: older devices read the session from Authorization.
  const renderer = forwardHeaders({ host: '127.0.0.1:1111' }, remote)
  assert.equal(renderer[DEVICE_SESSION_HEADER], 'sess-1')
  assert.equal(renderer.authorization, 'Bearer sess-1')

  // An MCP assistant on this machine authenticates with its own key, which
  // must reach the device — the proxy is the server URL it was given.
  const assistant = forwardHeaders({ host: '127.0.0.1:1111', authorization: 'Bearer mcp-key' }, remote)
  assert.equal(assistant[DEVICE_SESSION_HEADER], 'sess-1')
  assert.equal(assistant.authorization, 'Bearer mcp-key')

  // The local backend has no session; nothing is injected.
  const local = forwardHeaders({ host: '127.0.0.1:1111', authorization: 'Bearer mcp-key' }, { host: '127.0.0.1', port: 4242 })
  assert.equal(local[DEVICE_SESSION_HEADER], undefined)
  assert.equal(local.authorization, 'Bearer mcp-key')
})

test('logged request URLs never carry a profile PIN', () => {
  assert.equal(loggableUrl('/ws?realtime=1&profile=p&pin=1234&topic=chat:7'), '/ws?realtime=1&profile=p&pin=[redacted]&topic=chat:7')
  assert.equal(loggableUrl('/api/media/1/thumb?PIN=99'), '/api/media/1/thumb?PIN=[redacted]')
  assert.equal(loggableUrl('/api/spin=1?x=1'), '/api/spin=1?x=1')
  assert.equal(loggableUrl(undefined), '')
})

test('503s with no target rather than failing the connection', async () => {
  const dir = tmpDir()
  const port = await startProxy(dir)
  setProxyTarget(null)

  const res = await get(port, '/api/settings')
  assert.equal(res.status, 503)
  assert.equal(JSON.parse(res.body).detail, 'No active device')

  stopProxy()
  fs.rmSync(dir, { recursive: true, force: true })
})

test('accepts CORS preflights while no target is available', async () => {
  const dir = tmpDir()
  const port = await startProxy(dir)
  setProxyTarget(null)

  const res = await get(port, '/', {
    origin: 'app://stimma',
    'access-control-request-method': 'GET',
  }, 'OPTIONS')
  assert.equal(res.status, 204)
  assert.equal(res.headers['access-control-allow-origin'], 'app://stimma')

  stopProxy()
  fs.rmSync(dir, { recursive: true, force: true })
})

test('forwards method, path, headers, and ranged responses', async () => {
  const dir = tmpDir()
  const seen: { url?: string; headers?: http.IncomingHttpHeaders } = {}
  const up = await upstream((req, res) => {
    seen.url = req.url
    seen.headers = req.headers
    // Mimic a ranged thumbnail/video response.
    res.writeHead(206, {
      'content-type': 'image/webp',
      'content-range': 'bytes 0-3/1024',
      'accept-ranges': 'bytes',
    })
    res.end('abcd')
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  const res = await get(port, '/api/db/guid-1/thumbnail/hash?size=256', {
    'x-profile-id': 'profile-abc123',
    range: 'bytes=0-3',
  })

  assert.equal(seen.url, '/api/db/guid-1/thumbnail/hash?size=256')
  assert.equal(seen.headers?.['x-profile-id'], 'profile-abc123')
  assert.equal(seen.headers?.range, 'bytes=0-3')
  // 206 and the range headers have to survive verbatim or media breaks.
  assert.equal(res.status, 206)
  assert.equal(res.headers['content-range'], 'bytes 0-3/1024')
  assert.equal(res.body, 'abcd')

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('passes negotiated compression through byte for byte', async () => {
  // Remote servers gzip substantial JSON for clients that offer it. The
  // renderer negotiates and decodes; the proxy must forward its offer and the
  // encoded bytes with the headers that describe them.
  const dir = tmpDir()
  const json = Buffer.from(JSON.stringify({ items: Array.from({ length: 300 }, (_, id) => ({ id, text: 'repetitive chat body' })) }))
  const gzipped = zlib.gzipSync(json)
  const offers: (string | undefined)[] = []
  const up = await upstream((req, res) => {
    offers.push(req.headers['accept-encoding'])
    const gzipOk = /\bgzip\b/.test(req.headers['accept-encoding'] ?? '')
    const body = gzipOk ? gzipped : json
    res.writeHead(200, {
      'content-type': 'application/json',
      'content-length': String(body.length),
      vary: 'Accept-Encoding',
      ...(gzipOk ? { 'content-encoding': 'gzip' } : {}),
    })
    res.end(body)
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  const fetchRaw = (headers: Record<string, string>) => new Promise<{ headers: http.IncomingHttpHeaders; body: Buffer }>((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: '/api/chats/1/items', headers }, (res) => {
      const chunks: Buffer[] = []
      res.on('data', (chunk: Buffer) => chunks.push(chunk))
      res.on('end', () => resolve({ headers: res.headers, body: Buffer.concat(chunks) }))
    })
    req.on('error', reject)
    req.end()
  })

  const compressed = await fetchRaw({ 'accept-encoding': 'gzip, deflate, br' })
  assert.equal(offers[0], 'gzip, deflate, br')
  assert.equal(compressed.headers['content-encoding'], 'gzip')
  assert.equal(compressed.headers['content-length'], String(gzipped.length))
  assert.equal(compressed.headers.vary, 'Accept-Encoding')
  assert.deepEqual(compressed.body, gzipped)
  assert.deepEqual(zlib.gunzipSync(compressed.body), json)

  const plain = await fetchRaw({ 'accept-encoding': 'identity' })
  assert.equal(plain.headers['content-encoding'], undefined)
  assert.deepEqual(plain.body, json)

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('streams a body incrementally instead of buffering it', async () => {
  const dir = tmpDir()
  const up = await upstream((_req, res) => {
    res.writeHead(200, { 'content-type': 'text/plain' })
    res.write('first')
    // Flush a second chunk only after the client has seen the first.
    setTimeout(() => res.end('second'), 50)
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  const chunks: string[] = await new Promise((resolve, reject) => {
    const acc: string[] = []
    const req = http.request({ host: '127.0.0.1', port, path: '/stream' }, (res) => {
      res.setEncoding('utf8')
      res.on('data', (c) => acc.push(c))
      res.on('end', () => resolve(acc))
    })
    req.on('error', reject)
    req.end()
  })

  assert.ok(chunks.length >= 2, `expected multiple chunks, got ${JSON.stringify(chunks)}`)
  assert.equal(chunks.join(''), 'firstsecond')

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('502s when the upstream is gone', async () => {
  const dir = tmpDir()
  const up = await upstream((_req, res) => res.end('ok'))
  const deadPort = up.port
  await closeUpstream(up)

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: deadPort })

  const res = await get(port, '/api/settings')
  assert.equal(res.status, 502)

  stopProxy()
  fs.rmSync(dir, { recursive: true, force: true })
})

test('accepts CORS preflights while an upstream is booting', async () => {
  const dir = tmpDir()
  const up = await upstream((_req, res) => res.end('ok'))
  const deadPort = up.port
  await closeUpstream(up)

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: deadPort })

  const res = await get(port, '/', {
    origin: 'app://stimma',
    'access-control-request-method': 'GET',
  }, 'OPTIONS')
  assert.equal(res.status, 204)
  assert.equal(res.headers['access-control-allow-origin'], 'app://stimma')

  stopProxy()
  fs.rmSync(dir, { recursive: true, force: true })
})

test('splices a websocket upgrade end to end', async () => {
  const dir = tmpDir()
  const up = await upstream(() => {})
  up.server.on('upgrade', (_req, socket, head) => {
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n')
    if (head?.length) socket.write(head)
    // Echo, so we prove both directions are spliced.
    socket.on('data', (d) => socket.write(d))
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  const result: string = await new Promise((resolve, reject) => {
    const req = http.request({
      host: '127.0.0.1',
      port,
      path: '/ws',
      headers: { connection: 'Upgrade', upgrade: 'websocket' },
    })
    req.on('upgrade', (res, socket) => {
      assert.equal(res.statusCode, 101)
      socket.setEncoding('utf8')
      socket.once('data', (d: string) => {
        socket.destroy()
        resolve(d)
      })
      socket.write('ping')
    })
    req.on('error', reject)
    req.end()
  })

  assert.equal(result, 'ping')

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('503s an upgrade with no target instead of hanging', async () => {
  const dir = tmpDir()
  const port = await startProxy(dir)
  setProxyTarget(null)

  const status: string = await new Promise((resolve, reject) => {
    const socket = net.connect(port, '127.0.0.1', () => {
      socket.write(`GET /ws HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n`)
    })
    socket.setEncoding('utf8')
    socket.once('data', (d: string) => {
      socket.destroy()
      resolve(d.split('\r\n')[0])
    })
    socket.on('error', reject)
  })

  assert.match(status, /503/)

  stopProxy()
  fs.rmSync(dir, { recursive: true, force: true })
})

test('rejects a foreign Host on requests and upgrades (DNS rebinding)', async () => {
  const dir = tmpDir()
  let reached = 0
  const up = await upstream((_req, res) => { reached++; res.end('ok') })
  up.server.on('upgrade', (_req, socket) => { reached++; socket.destroy() })
  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  assert.equal((await get(port, '/api/settings')).status, 200)
  assert.equal((await get(port, '/api/settings', { host: `localhost:${port}` })).status, 200)
  assert.equal((await get(port, '/api/settings', { host: `attacker.example:${port}` })).status, 421)
  const before = reached
  const status: string = await new Promise((resolve, reject) => {
    const socket = net.connect(port, '127.0.0.1', () => {
      socket.write(`GET /ws HTTP/1.1\r\nHost: attacker.example:${port}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n`)
    })
    socket.setEncoding('utf8')
    socket.once('data', (d: string) => {
      socket.destroy()
      resolve(d.split('\r\n')[0])
    })
    socket.on('error', reject)
  })
  assert.match(status, /421/)
  assert.equal(reached, before)

  stopProxy()
  await closeUpstream(up)
})

test('reuses the same port across restarts so the renderer origin is stable', async () => {
  const dir = tmpDir()

  const first = await startProxy(dir)
  stopProxy()

  const second = await startProxy(dir)
  assert.equal(second, first, 'proxy port must survive a restart to keep the HTTP cache warm')
  stopProxy()

  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'proxy-port.json'), 'utf8')).port, first)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('falls back to a fresh port when the remembered one is taken', async () => {
  const dir = tmpDir()

  const first = await startProxy(dir)
  stopProxy()

  // Squat on the remembered port, as another sandbox or app would.
  const squatter = net.createServer()
  await new Promise<void>((resolve) => squatter.listen(first, '127.0.0.1', resolve))

  const second = await startProxy(dir)
  assert.notEqual(second, first)
  assert.equal(getProxyPort(), second)
  // The new port is remembered in turn.
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'proxy-port.json'), 'utf8')).port, second)

  stopProxy()
  await new Promise((resolve) => squatter.close(resolve))
  fs.rmSync(dir, { recursive: true, force: true })
})

/**
 * uvicorn closes idle keep-alive connections; a pooled socket it has just
 * closed fails on first use with "socket hang up". That is a pool artefact,
 * not a dead route: a bodiless request must be replayed on a fresh
 * connection, the renderer must see the real answer, and the failure
 * listener must stay quiet.
 */
test('retries a bodiless request once when a pooled socket was closed upstream', async () => {
  const dir = tmpDir()
  let hits = 0
  let connections = 0
  const upstream = http.createServer((req, res) => {
    hits += 1
    // Close right behind the response. The proxy's pool learns of the FIN a
    // task later than the renderer learns of the response, so a request
    // issued in between is guaranteed to reuse the dead socket. (res.socket
    // is detached by the time 'finish' fires; hold the socket from req.)
    const socket = req.socket
    res.on('finish', () => socket.end())
    res.writeHead(200, { 'content-type': 'text/plain', connection: 'keep-alive' })
    res.end(`hit ${hits}`)
  })
  upstream.on('connection', () => (connections += 1))
  await new Promise<void>((resolve) => upstream.listen(0, '127.0.0.1', resolve))
  const upstreamPort = (upstream.address() as net.AddressInfo).port

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: upstreamPort })

  const first = await get(port, '/api/one')
  assert.equal(first.status, 200)
  const second = await get(port, '/api/two')
  assert.equal(second.status, 200, 'the replayed request reaches upstream')
  assert.equal(second.body, 'hit 2')
  assert.equal(connections, 2, 'the retry opened a fresh connection')

  stopProxy()
  await new Promise<void>((resolve) => upstream.close(() => resolve()))
})

test('caches hash-keyed media with Cache-Control: no-store, evicts by hash, and bypasses PIN requests', async () => {
  const dir = tmpDir()
  let upstreamHits = 0
  const up = await upstream((_req, res) => {
    upstreamHits += 1
    res.writeHead(200, {
      'content-type': 'image/webp',
      'cache-control': 'no-store',
      'x-stimma-profile-open': '1',
      'x-stimma-media-cacheable': '1',
    })
    res.end(`thumb-v${upstreamHits}`)
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  // 1. First request misses cache and hits upstream.
  const first = await get(port, '/api/db/guid_a/thumbnail/hash_001?size=256')
  assert.equal(first.status, 200)
  assert.equal(first.body, 'thumb-v1')
  assert.equal(first.headers['cache-control'], 'no-store')
  assert.equal(upstreamHits, 1)
  assert.deepEqual(listProxyMediaCacheHashes('guid_a'), ['hash_001'])

  // 2. Second request is served from the proxy's surgical cache with no-store.
  const second = await get(port, '/api/db/guid_a/thumbnail/hash_001?size=256')
  assert.equal(second.status, 200)
  assert.equal(second.body, 'thumb-v1')
  assert.equal(second.headers['cache-control'], 'no-store')
  assert.equal(second.headers['x-stimma-media-cache'], 'HIT')
  assert.equal(upstreamHits, 1)

  // 3. Surgical eviction forces the next request to hit upstream again.
  assert.equal(evictProxyMediaCacheHashes('guid_a', ['hash_001']), 1)
  assert.deepEqual(listProxyMediaCacheHashes('guid_a'), [])
  const afterEvict = await get(port, '/api/db/guid_a/thumbnail/hash_001?size=256')
  assert.equal(afterEvict.body, 'thumb-v2')
  assert.equal(upstreamHits, 2)

  // 4. Requests carrying a profile PIN always bypass the disk cache.
  const pin1 = await get(port, '/api/db/guid_a/thumbnail/hash_pin?size=256&pin=9999')
  const pin2 = await get(port, '/api/db/guid_a/thumbnail/hash_pin?size=256&pin=9999')
  assert.equal(pin1.body, 'thumb-v3')
  assert.equal(pin2.body, 'thumb-v4')
  assert.equal(upstreamHits, 4)
  assert.ok(!listProxyMediaCacheHashes('guid_a').includes('hash_pin'))

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('S1: enforces PIN authorization on cache hits, evicts on PIN enable, and fails closed across restart', async () => {
  const dir = tmpDir()
  let pinProtected = false
  let mediaHits = 0
  const up = await upstream((req, res) => {
    if (req.method === 'PATCH' && req.url === '/api/profiles/p1/pin') {
      pinProtected = true
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ success: true, has_pin: true, db_guid: 'guid_pin_test' }))
      return
    }
    if (req.url?.startsWith('/api/db/guid_pin_test/thumbnail/')) {
      mediaHits += 1
      if (pinProtected) {
        res.writeHead(403, { 'content-type': 'application/json', 'cache-control': 'no-store' })
        res.end(JSON.stringify({ detail: 'PIN required' }))
        return
      }
      res.writeHead(200, {
        'content-type': 'image/webp',
        'cache-control': 'no-store',
        'x-stimma-profile-open': '1',
        'x-stimma-media-cacheable': '1',
      })
      res.end(`secret-v${mediaHits}`)
      return
    }
    res.writeHead(404)
    res.end()
  })

  try {
    const port1 = await startProxy(dir)
    setProxyTarget({ host: '127.0.0.1', port: up.port })

    // Warm cache while profile is open.
    const warm = await get(port1, '/api/db/guid_pin_test/thumbnail/hash_secret?size=128', { connection: 'close' })
    assert.equal(warm.status, 200)
    assert.equal(mediaHits, 1)
    const hit = await get(port1, '/api/db/guid_pin_test/thumbnail/hash_secret?size=128', { connection: 'close' })
    assert.equal(hit.headers['x-stimma-media-cache'], 'HIT')
    assert.equal(mediaHits, 1)

    // Restart proxy while disk cache still holds bytes on disk; cold start must NOT serve HIT
    // if backend now requires a PIN.
    stopProxy()
    pinProtected = true
    const port2 = await startProxy(dir)
    setProxyTarget({ host: '127.0.0.1', port: up.port })

    const afterRestartLocked = await get(port2, '/api/db/guid_pin_test/thumbnail/hash_secret?size=128', { connection: 'close' })
    assert.equal(afterRestartLocked.status, 403)
    assert.equal(afterRestartLocked.headers['x-stimma-media-cache'], undefined)
    assert.deepEqual(listProxyMediaCacheHashes('guid_pin_test'), [])

    // Re-open, warm again, then enable PIN via PATCH /api/profiles/p1/pin while proxy is running.
    pinProtected = false
    const rewarm = await get(port2, '/api/db/guid_pin_test/thumbnail/hash_secret?size=128', { connection: 'close' })
    assert.equal(rewarm.status, 200)
    assert.deepEqual(listProxyMediaCacheHashes('guid_pin_test'), ['hash_secret'])

    const patchRes = await get(port2, '/api/profiles/p1/pin', { connection: 'close' }, 'PATCH')
    assert.equal(patchRes.status, 200)
    assert.deepEqual(listProxyMediaCacheHashes('guid_pin_test'), [])

    const blocked = await get(port2, '/api/db/guid_pin_test/thumbnail/hash_secret?size=128', { connection: 'close' })
    assert.equal(blocked.status, 403)
    assert.equal(blocked.headers['x-stimma-media-cache'], undefined)
  } finally {
    stopProxy()
    await closeUpstream(up)
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('S3: in-flight upstream response evicted mid-stream never resurrects deleted hash on disk', async () => {
  const dir = tmpDir()
  let upstreamHits = 0
  let releaseSecondChunk: (() => void) | null = null
  let firstChunkSent: (() => void) | null = null
  const firstChunkPromise = new Promise<void>((resolve) => {
    firstChunkSent = resolve
  })

  const up = await upstream((_req, res) => {
    upstreamHits += 1
    if (upstreamHits === 1) {
      res.writeHead(200, {
        'content-type': 'image/webp',
        'cache-control': 'no-store',
        'x-stimma-profile-open': '1',
        'x-stimma-media-cacheable': '1',
      })
      res.write('deleted-bytes-')
      firstChunkSent?.()
      releaseSecondChunk = () => res.end('tail')
      return
    }
    res.writeHead(404, { 'content-type': 'application/json', 'cache-control': 'no-store' })
    res.end(JSON.stringify({ detail: 'Not found' }))
  })

  const port = await startProxy(dir)
  setProxyTarget({ host: '127.0.0.1', port: up.port })

  const inflight = get(port, '/api/db/guid_race/thumbnail/hash_victim?size=256')
  await firstChunkPromise

  // Evict while upstream response is still streaming.
  evictProxyMediaCacheHashes('guid_race', ['hash_victim'])
  releaseSecondChunk!()

  const firstRes = await inflight
  assert.equal(firstRes.status, 200)
  assert.equal(firstRes.body, 'deleted-bytes-tail')

  // The stale in-flight write must have been discarded.
  assert.deepEqual(listProxyMediaCacheHashes('guid_race'), [])
  const followUp = await get(port, '/api/db/guid_race/thumbnail/hash_victim?size=256')
  assert.equal(followUp.status, 404)
  assert.equal(followUp.headers['x-stimma-media-cache'], undefined)

  stopProxy()
  await closeUpstream(up)
  fs.rmSync(dir, { recursive: true, force: true })
})

test('S14: invalidateProxyMediaCacheWrites discards in-flight fills even when cache index was empty', async () => {
  const dir = tmpDir()
  let releaseBody: (() => void) | null = null
  let startedResolve: (() => void) | null = null
  const started = new Promise<void>((resolve) => {
    startedResolve = resolve
  })
  let hits = 0

  const up = await upstream((_req, res) => {
    hits += 1
    if (hits === 1) {
      res.writeHead(200, {
        'content-type': 'image/webp',
        'cache-control': 'no-store',
        'x-stimma-profile-open': '1',
        'x-stimma-media-cacheable': '1',
      })
      res.write('stale-')
      startedResolve?.()
      releaseBody = () => res.end('payload')
      return
    }
    res.writeHead(404, { 'content-type': 'application/json', 'cache-control': 'no-store' })
    res.end(JSON.stringify({ detail: 'Deleted' }))
  })

  try {
    const port = await startProxy(dir)
    setProxyTarget({ host: '127.0.0.1', port: up.port })

    const inflight = get(port, '/api/db/guid_s14/thumbnail/hash_inflight?size=128')
    await started

    // Cache index is still empty when epoch advances and invalidates pending writes.
    assert.deepEqual(listProxyMediaCacheHashes('guid_s14'), [])
    invalidateProxyMediaCacheWrites('guid_s14')
    releaseBody!()

    const first = await inflight
    assert.equal(first.status, 200)
    assert.equal(first.body, 'stale-payload')
    assert.deepEqual(listProxyMediaCacheHashes('guid_s14'), [])

    const second = await get(port, '/api/db/guid_s14/thumbnail/hash_inflight?size=128')
    assert.equal(second.status, 404)
    assert.equal(second.headers['x-stimma-media-cache'], undefined)
  } finally {
    stopProxy()
    await closeUpstream(up)
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('S23: open-profile response without x-stimma-media-cacheable is not cached and keeps profile open', async () => {
  const dir = tmpDir()
  let variantHits = 0
  let thumbHits = 0
  const up = await upstream((req, res) => {
    if (req.url?.includes('/variant/screen')) {
      variantHits += 1
      if (variantHits === 1) {
        // Transient fallback: open profile, 200 OK, but NOT cache-eligible.
        res.writeHead(200, {
          'content-type': 'image/png',
          'cache-control': 'no-store',
          'x-stimma-profile-open': '1',
        })
        res.end('full-original-fallback')
        return
      }
      res.writeHead(200, {
        'content-type': 'image/webp',
        'cache-control': 'no-store',
        'x-stimma-profile-open': '1',
        'x-stimma-media-cacheable': '1',
      })
      res.end('generated-screen-variant')
      return
    }
    thumbHits += 1
    res.writeHead(200, {
      'content-type': 'image/webp',
      'cache-control': 'no-store',
      'x-stimma-profile-open': '1',
      'x-stimma-media-cacheable': '1',
    })
    res.end(`durable-thumb-${thumbHits}`)
  })

  try {
    const port = await startProxy(dir)
    setProxyTarget({ host: '127.0.0.1', port: up.port })

    // Warm durable thumbnail first.
    const t1 = await get(port, '/api/db/guid_s23/thumbnail/hash_t1?size=128')
    assert.equal(t1.status, 200)
    assert.equal(thumbHits, 1)

    // Transient variant fallback returns 200 but is NOT cached.
    const v1 = await get(port, '/api/db/guid_s23/media/by-hash/hash_v1/variant/screen?v=1')
    assert.equal(v1.status, 200)
    assert.equal(v1.body, 'full-original-fallback')
    assert.ok(!listProxyMediaCacheHashes('guid_s23').includes('hash_v1'))

    // Existing durable cache entry for the open profile was NOT evicted by the transient fallback.
    const t2 = await get(port, '/api/db/guid_s23/thumbnail/hash_t1?size=128')
    assert.equal(t2.headers['x-stimma-media-cache'], 'HIT')
    assert.equal(thumbHits, 1)

    // Retry of the variant reaches upstream, succeeds with cacheable header, and caches cleanly.
    const v2 = await get(port, '/api/db/guid_s23/media/by-hash/hash_v1/variant/screen?v=1')
    assert.equal(v2.status, 200)
    assert.equal(v2.body, 'generated-screen-variant')
    assert.equal(variantHits, 2)

    const v3 = await get(port, '/api/db/guid_s23/media/by-hash/hash_v1/variant/screen?v=1')
    assert.equal(v3.headers['x-stimma-media-cache'], 'HIT')
    assert.equal(v3.body, 'generated-screen-variant')
    assert.equal(variantHits, 2)
  } finally {
    stopProxy()
    await closeUpstream(up)
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('advertises a dedicated media listener port sharing the surgical media cache', async () => {
  const dir = tmpDir()
  let upstreamHits = 0
  const up = await upstream((req, res) => {
    if (req.url === '/') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end('{"status":"ok"}')
      return
    }
    upstreamHits++
    res.writeHead(200, {
      'content-type': 'image/jpeg',
      'x-stimma-profile-open': '1',
      'x-stimma-media-cacheable': '1',
    })
    res.end(`thumb-bytes-${upstreamHits}`)
  })

  try {
    const port = await startProxy(dir)
    const mediaPort = getProxyMediaPort()
    assert.ok(mediaPort !== null && mediaPort !== port, 'media listener uses its own loopback port')
    setProxyTarget({ host: '127.0.0.1', port: up.port })

    const health = await get(port, '/', { origin: 'app://stimma' })
    assert.equal(health.status, 200)
    assert.equal(health.headers['x-stimma-media-origin'], `http://127.0.0.1:${mediaPort}`)
    assert.match(String(health.headers['access-control-expose-headers'] ?? ''), /x-stimma-media-origin/i)

    // Warm via mediaPort, verify cache hit from primary port and vice versa.
    const first = await get(mediaPort!, '/api/db/guid_media_port/thumbnail/hash_mp1?size=256')
    assert.equal(first.status, 200)
    assert.equal(first.body, 'thumb-bytes-1')
    assert.equal(upstreamHits, 1)

    const second = await get(port, '/api/db/guid_media_port/thumbnail/hash_mp1?size=256')
    assert.equal(second.status, 200)
    assert.equal(second.headers['x-stimma-media-cache'], 'HIT')
    assert.equal(second.body, 'thumb-bytes-1')
    assert.equal(upstreamHits, 1)
  } finally {
    stopProxy()
    await closeUpstream(up)
    fs.rmSync(dir, { recursive: true, force: true })
  }
})



