import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

// Greet like a server without realtime scopes, which sends every event.
const welcome = ws => ws.send(JSON.stringify({ event: 'connected', data: {} }))

const instrument = { name: 'chat-queue-fixture', enforce: 'pre', transform(source, id) {
  if (id.endsWith('/src/views/ChatView.vue')) return source.replace('</script>', 'window.queueView = { messageQueue, messageInput, inputAttachments, agentRunning, modelsFetched, sendMessage, resyncItems, loadItems }; defineExpose({})\n</script>')
} }
const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)), plugins: [instrument, ...base.plugins],
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/chatQueue.ts', import.meta.url)), name: 'ChatQueueTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)

test('Enter steers into the running turn, Alt+Enter queues, and the server delivers what it accepted', async t => {
  const browser = await chromium.launch()
  t.after(() => browser.close())
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const posts = []
  let serverItems = []
  let steerStatus = 200
  let socket
  await page.routeWebSocket(/\/ws(\?.*)?$/, ws => { socket = ws; welcome(ws) })
  await page.route('**/*', async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (request.method() === 'POST' && path.startsWith('/api/chats/')) posts.push({ path, body: request.postDataJSON() })
    if (/^\/api\/chats\/\d+$/.test(path)) return route.fulfill({ json: { id: Number(path.split('/').pop()), name: 'Queue test', model_slug: 'test', generation_settings: {} } })
    if (path.endsWith('/plan-status')) return route.fulfill({ json: { has_plan: true, status: 'running' } })
    if (path.endsWith('/steer')) return route.fulfill({ status: steerStatus, json: {} })
    if (path.endsWith('/items') && request.method() === 'POST') return route.fulfill({ json: { id: 99, item_type: 'user_message', message_text: request.postDataJSON().message_text } })
    if (path.endsWith('/items')) return route.fulfill({ json: { items: serverItems, has_more: false } })
    if (path === '/api/models/available') return route.fulfill({ json: { models: [{ slug: 'test', name: 'Test', available: true, selectable: true, source: 'endpoint' }], global_default: 'test', cloud_status: 'available', llm_configured: true } })
    if (path.includes('skills') || path.includes('markers')) return route.fulfill({ json: [] })
    return route.fulfill({ json: {} })
  })
  await page.goto('http://chat-queue.test/')
  await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
  await expect.poll(() => page.evaluate(() => window.queueView?.modelsFetched.value)).toBe(true)
  await expect.poll(() => page.evaluate(() => window.queueView.agentRunning.value)).toBe(true)
  await expect.poll(() => Boolean(socket)).toBe(true)

  const queue = () => page.evaluate(() => window.queueView.messageQueue.value.map(m => ({ text: m.text, mode: m.mode, steering: m.steering })))
  const steers = () => posts.filter(p => p.path === '/api/chats/1/steer')
  const itemPosts = () => posts.filter(p => p.path === '/api/chats/1/items')
  const send = (text, attachments = []) => page.evaluate(([text, attachments]) => {
    window.queueView.messageInput.value = text
    window.queueView.inputAttachments.value = attachments
    return window.queueView.sendMessage()
  }, [text, attachments])
  const textarea = page.locator('textarea.chat-input-textarea')
  const deliver = steerId => socket.send(JSON.stringify({ event: 'chat_item_created', data: { chat_id: 1, item: {
    id: Math.floor(Math.random() * 1e6), item_type: 'user_message', message_text: 'delivered', item_metadata: { steer_id: steerId },
  } } }))

  // Plain Enter while the agent runs steers straight into the turn, attachments and all.
  await send('Match the grade of these two', [{ media_id: 11 }, { media_id: 12 }])
  await expect.poll(queue).toEqual([{ text: 'Match the grade of these two', mode: 'steer', steering: true }])
  await expect.poll(() => steers().length).toBe(1)
  assert.equal(steers()[0].body.message_text, 'Match the grade of these two')
  assert.deepEqual(steers()[0].body.selected_media_ids, [11, 12])
  await expect(page.getByText('Steering')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Delete' })).toHaveCount(0)
  deliver(steers()[0].body.steer_id)
  await expect.poll(queue).toEqual([])

  // Alt+Enter holds a message for after the turn; its Steer button promotes it.
  await textarea.fill('then put the best one on a template')
  await textarea.press('Alt+Enter')
  await textarea.fill('square, not 16:9')
  await textarea.press('Alt+Enter')
  assert.deepEqual(await queue(), [
    { text: 'then put the best one on a template', mode: 'queue', steering: false },
    { text: 'square, not 16:9', mode: 'queue', steering: false },
  ])
  assert.equal(steers().length, 1)
  await page.getByRole('button', { name: 'Steer' }).nth(1).click()
  await expect.poll(queue).toEqual([
    { text: 'then put the best one on a template', mode: 'queue', steering: false },
    { text: 'square, not 16:9', mode: 'steer', steering: true },
  ])
  deliver(steers()[1].body.steer_id)
  await expect.poll(queue).toEqual([{ text: 'then put the best one on a template', mode: 'queue', steering: false }])

  // Edit pulls one queued message back into the composer.
  await textarea.fill('')
  await page.getByRole('button', { name: 'Edit', exact: true }).click()
  await expect.poll(queue).toEqual([])
  assert.equal(await page.evaluate(() => window.queueView.messageInput.value), 'then put the best one on a template')

  // A steer the server refuses (its run isn't registered) is retried.
  steerStatus = 409
  await send('make it warmer')
  await expect.poll(() => steers().length).toBe(3)
  await expect.poll(queue).toEqual([{ text: 'make it warmer', mode: 'steer', steering: false }])
  steerStatus = 200
  await expect.poll(() => steers().length, { timeout: 3000 }).toBe(4)
  await expect.poll(queue).toEqual([{ text: 'make it warmer', mode: 'steer', steering: true }])

  // A steer the server accepted is the server's to deliver: the turn ending
  // never sends it again, as a message or a steer. The server's next turn
  // carries it (a steer left over at the end of a turn opens one more).
  await page.evaluate(() => { window.queueView.messageInput.value = '' })
  socket.send(JSON.stringify({ event: 'agent_stopped', data: { chat_id: 1, reason: 'completed' } }))
  await page.waitForTimeout(1500) // past the steer retry
  assert.equal(itemPosts().length, 0)
  assert.equal(steers().length, 4)
  assert.deepEqual(await queue(), [{ text: 'make it warmer', mode: 'steer', steering: true }])
  socket.send(JSON.stringify({ event: 'agent_started', data: { chat_id: 1 } }))
  await expect.poll(() => page.evaluate(() => window.queueView.agentRunning.value)).toBe(true)
  assert.equal(steers().length, 4, 'not steered again into the next turn either')

  // Stop: accepted steers stay with the server (they go out with the next
  // message); only what it never took is sent, once the turn is over.
  await textarea.fill('and a square crop')
  await textarea.press('Alt+Enter')
  await send('no text overlay')
  await expect.poll(() => steers().length).toBe(5)
  await page.getByRole('button', { name: 'Stop' }).click()
  await expect.poll(() => posts.some(p => p.path === '/api/chats/1/stop')).toBe(true)
  assert.equal(await page.evaluate(() => window.queueView.messageInput.value), '')
  assert.equal((await queue()).length, 3)
  socket.send(JSON.stringify({ event: 'agent_stopped', data: { chat_id: 1, reason: 'cancelled' } }))
  await expect.poll(() => itemPosts().length).toBe(1)
  assert.equal(itemPosts()[0].body.message_text, 'and a square crop')
  await page.waitForTimeout(1500)
  assert.equal(itemPosts().length, 1, 'no accepted steer is posted again after the turn ends')
  assert.equal(steers().length, 5)
  assert.deepEqual(await queue(), [
    { text: 'make it warmer', mode: 'steer', steering: true },
    { text: 'no text overlay', mode: 'steer', steering: true },
  ])
  // The server delivers them with that message's turn.
  deliver(steers()[3].body.steer_id)
  deliver(steers()[4].body.steer_id)
  await expect.poll(queue).toEqual([])

  // A steer a stopping turn refuses (409) is sent after the turn ends, exactly once.
  steerStatus = 409
  await send('add a thin border')
  await expect.poll(() => steers().length).toBeGreaterThan(5)
  await expect.poll(queue).toEqual([{ text: 'add a thin border', mode: 'steer', steering: false }])
  socket.send(JSON.stringify({ event: 'agent_stopped', data: { chat_id: 1, reason: 'cancelled' } }))
  await expect.poll(() => itemPosts().length).toBe(2)
  assert.equal(itemPosts()[1].body.message_text, 'add a thin border')
  await page.waitForTimeout(2500) // the steer retry and the queue watchdog had their chance
  assert.equal(itemPosts().filter(p => p.body.message_text === 'add a thin border').length, 1)
  await expect.poll(queue).toEqual([])
  steerStatus = 200

  // A steer the server drops (its turn was deleted) leaves the queue.
  await send('make it pop')
  await expect.poll(queue).toEqual([{ text: 'make it pop', mode: 'steer', steering: true }])
  socket.send(JSON.stringify({ event: 'chat_steers_dropped', data: { chat_id: 1, steer_ids: [steers().at(-1).body.steer_id] } }))
  await expect.poll(queue).toEqual([])

  // A delivery missed over WebSocket still acknowledges the steer when the
  // transcript is reconciled (reconnect/KeepAlive), or loaded afresh.
  for (const reload of ['resyncItems', 'loadItems']) {
    const previousSteers = steers().length
    await send(`delivered during ${reload}`)
    await expect.poll(() => steers().length).toBe(previousSteers + 1)
    const steer = steers().at(-1).body
    serverItems = [{
      id: 1000 + serverItems.length, item_type: 'user_message',
      message_text: steer.message_text,
      item_metadata: reload === 'loadItems'
        ? JSON.stringify({ steer_id: steer.steer_id }) : { steer_id: steer.steer_id },
    }, ...serverItems]
    await page.evaluate(reload => window.queueView[reload](), reload)
    await expect.poll(queue).toEqual([])
    await expect(textarea).toHaveValue('')
  }

  // Leaving a chat with messages queued puts them in that chat's composer;
  // a steer the server holds stays with the server (and in the chat's queue).
  await textarea.fill('keep this one')
  await textarea.press('Alt+Enter')
  await send('a steer the server holds')
  await expect.poll(queue).toEqual([
    { text: 'keep this one', mode: 'queue', steering: false },
    { text: 'a steer the server holds', mode: 'steer', steering: true },
  ])
  await page.evaluate(() => window.queueTest.router.push('/chat/2'))
  await expect.poll(queue).toEqual([])
  await page.evaluate(() => window.queueTest.router.push('/chat/1'))
  await expect.poll(() => page.evaluate(() => window.queueView.messageInput.value)).toBe('keep this one')
  await expect.poll(queue).toEqual([{ text: 'a steer the server holds', mode: 'steer', steering: true }])
  assert.equal(itemPosts().length, 2)
  assert.deepEqual(errors, [])
})
