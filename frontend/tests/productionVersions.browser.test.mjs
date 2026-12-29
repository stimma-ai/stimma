// The versions of one video and its one stored draft, against the real server:
// its routes, its database, its program and its renderer, with only the time a
// render takes held in the test's hands. Nothing somebody typed is lost
// because a version was being saved, in this window or another one.
import assert from 'node:assert/strict'
import test from 'node:test'
import { spawn } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { build } from 'vite'
import { chromium, expect } from '@playwright/test'
import config from '../vite.config.js'

const SHOTS = process.env.PRODUCTION_SHOTS_DIR || ''
const backend = fileURLToPath(new URL('../../backend', import.meta.url))
const scratch = mkdtempSync(join(tmpdir(), 'production-versions-'))

const python = `
import asyncio, json, os, socket, sys
from pathlib import Path
import uvicorn
from fastapi import HTTPException
from tests import conftest
from productions.tests import app_support

PROGRAM = """@production(width=320, height=180, fps=24, background="#101014")
def build(p):
    a = p.card("night", dur=1.5, color="#1B1430")
    p.text("title", "Night market", over=a, style="title")
    p.lower_third("who", "Tina", "Host", over=a)
"""

async def main():
    data = Path(os.environ['STIMMA_CACHE_DIR']) / 'data'
    (data / 'default').mkdir(parents=True)
    (data / 'config.yaml').write_text(conftest.MINIMAL_CONFIG)
    stack = conftest.test_app.__wrapped__(data)
    app = await anext(stack)
    app_support.productions_routes.__wrapped__(app)
    sessions = await conftest.db_session.__wrapped__(app)
    from sqlalchemy import select
    from database import Asset, AssetRevision, UserPreference
    from productions import bundle, render, routes
    async with sessions() as s:
        s.add(UserPreference(key='experimental_productions', value='{"enabled": true}'))
        await s.commit()

    # Every render waits for the gate, and fails when it is told to.
    gate, fail = asyncio.Event(), {'now': False}
    gate.set()
    really = render.render_timeline
    async def held(*args, **kwargs):
        await gate.wait()
        if fail['now']:
            raise HTTPException(status_code=500, detail='No room')
        return await really(*args, **kwargs)
    render.render_timeline = held

    @app.post('/test/gate/{how}')
    async def set_gate(how: str):
        fail['now'] = how == 'fail'
        gate.clear() if how == 'shut' else gate.set()
        return {}

    @app.get('/test/video/{asset_id}')
    async def video(asset_id: int):
        async with sessions() as s:
            asset = await s.get(Asset, asset_id)
            rows = (await s.scalars(select(AssetRevision).where(AssetRevision.asset_id == asset_id).order_by(AssetRevision.id))).all()
            return {'asset': asset_id, 'versions': [[r.id, r.primary_media_id] for r in rows], 'draft': await bundle.get_draft(s, asset_id)}

    @app.post('/test/video')
    async def new_video():
        """A video with two versions behind it."""
        async with sessions() as s:
            media_id, asset_id, _, _ = await app_support.make_video(s, Path(os.environ['STIMMA_CACHE_DIR']), name=os.urandom(4).hex(), program=PROGRAM, slots={})
            chat = (await routes.edit_video(media_id, None, s))['chat_id']
        async with sessions() as s:
            await routes.save_revision(media_id, routes.RevisionRequest(edits={'overrides': {'title': {'text': 'Second'}}}), s)
        return {'asset': asset_id, 'chat': chat}

    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan='off', log_level='error', access_log=False))
    async def ready():
        while not server.started:
            await asyncio.sleep(0.05)
        print(json.dumps({'port': sock.getsockname()[1]}), flush=True)
    asyncio.create_task(ready())
    # Up until the test lets go of its input.
    async def until():
        await asyncio.to_thread(sys.stdin.read)
        server.should_exit = server.force_exit = True
    asyncio.create_task(until())
    await server.serve(sockets=[sock])
    await stack.aclose()

asyncio.run(main())
`
const [cmd, args] = process.platform === 'win32' ? ['uv', []] : ['nice', ['-n', '15', 'uv']]
const server = spawn(cmd, [...args, 'run', '--no-sync', 'python', '-c', python], { cwd: backend, env: { ...process.env, STIMMA_CACHE_DIR: scratch, PYTHONPATH: backend }, stdio: ['pipe', 'pipe', 'pipe'] })
let said = ''
server.stderr.on('data', data => { said = (said + data).slice(-4000) })
test.after(async () => {
  const gone = new Promise(resolve => server.once('exit', resolve))
  server.stdin.end()
  await gone
  rmSync(scratch, { recursive: true, force: true })
})
const origin = await new Promise((resolve, reject) => {
  server.once('exit', code => reject(new Error(`the server ended: ${code}\n${said}`)))
  createInterface({ input: server.stdout }).on('line', line => { if (line.startsWith('{"port"')) resolve(`http://127.0.0.1:${JSON.parse(line).port}`) })
})

const base = config({})
const built = await build({ ...base, configFile: false, logLevel: 'error',
  root: fileURLToPath(new URL('..', import.meta.url)),
  define: { ...base.define, 'process.env.NODE_ENV': '"production"' },
  build: { write: false, minify: false, lib: { entry: fileURLToPath(new URL('./fixtures/productionStage.ts', import.meta.url)), name: 'ProductionVersionsTest', formats: ['iife'] } },
})
const output = (Array.isArray(built) ? built : [built]).flatMap(result => result.output)
const browser = await chromium.launch()
test.after(() => browser.close())

const api = async (path, method = 'GET') => {
  const res = await fetch(`${origin}/test/${path}`, { method, headers: { 'X-Profile-ID': 'default' } })
  if (!res.ok) throw new Error(`${path}: ${res.status} ${await res.text()}`)
  return res.json()
}
const gate = how => api(`gate/${how}`, 'POST')
const newVideo = async () => { await gate('open'); return api('video', 'POST') }
const stored = async asset => (await api(`video/${asset}`)).draft
const titleStored = async asset => (await stored(asset))?.overrides?.title ?? null

/** A window of its own on the video as the server has it now, being edited. */
async function open(t, video, { delay = 0 } = {}) {
  const context = await browser.newContext({ viewport: { width: 1220, height: 860 }, colorScheme: 'dark', extraHTTPHeaders: { 'X-Profile-ID': 'default' } })
  t.after(() => context.close())
  const page = await context.newPage()
  page.setDefaultTimeout(10000)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  t.after(() => assert.deepEqual(errors, []))
  const wire = { delay }
  await page.route('**/*', async route => {
    const url = route.request().url()
    if (!url.startsWith(origin)) return route.abort()
    if (new URL(url).pathname === '/stage') return route.fulfill({ contentType: 'text/html', body: '<div id="app"></div>' })
    if (wire.delay && url.endsWith('/timeline')) await new Promise(resolve => setTimeout(resolve, wire.delay))
    return route.continue().catch(() => {})
  })
  const load = async () => {
    const now = { ...await api(`video/${video.asset}`), chat: video.chat }
    await page.goto(`${origin}/stage`)
    await page.evaluate(v => { window.video = v }, now)
    for (const asset of output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css'))) await page.addStyleTag({ content: String(asset.source) })
    await page.addScriptTag({ content: output.find(item => item.type === 'chunk').code })
    await page.waitForFunction(() => window.stage)
    await page.evaluate(() => { window.stage.width.value = 1180; window.stage.height.value = 820 })
    await page.getByTestId('production-edit').click()
    await page.locator('[data-item="title"]').click()
    if (await page.getByTestId('production-panel-open').isVisible()) await page.getByTestId('production-panel-open').click()
    await expect(page.getByTestId('production-words').first()).toBeVisible()
    return now
  }
  const now = await load()
  return { page, wire, versions: now.versions, reload: load }
}
const field = page => page.getByTestId('production-words').first()
async function type(page, words) {
  await field(page).click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type(words)
}
const pick = (page, media) => page.evaluate(m => window.stage.pick(m), media)
/** Another version while one is being saved: watched, with the reason where Edit is. */
async function watchedOnly(page) {
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  await expect(page.getByTestId('production-edit')).toBeDisabled()
  await expect(page.getByTestId('production-edit')).toHaveText('Saving…')
  await expect(page.getByTestId('production-words')).toHaveCount(0)
  await page.getByTestId('production-stage').hover()
  await page.keyboard.type('swq')
}
/** And changed again once that is done. */
async function editable(page) {
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'edit', { timeout: 15000 })
  await page.locator('[data-item="title"]').click()
  await expect(field(page)).toBeVisible()
}
const saves = async (asset, n) => { await expect.poll(async () => (await api(`video/${asset}`)).versions.length, { timeout: 20000 }).toBe(n) }

test('an older version cannot be changed while one is being saved, and what is changed there after it stays', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, versions, reload } = await open(t, video)
  await type(page, 'Fin saved')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await pick(page, versions[0][1])
  await watchedOnly(page)
  // It is that version, and nothing of what is being saved.
  await expect(page.locator('[data-item="title"]')).toHaveCount(0)
  if (SHOTS) { mkdirSync(SHOTS, { recursive: true }); await page.getByTestId('artifact-stage').screenshot({ path: join(SHOTS, 'version-saving.png') }) }
  await gate('open')
  await saves(video.asset, 3)
  await editable(page)
  await expect(field(page)).toHaveValue('Night market')
  assert.equal(await stored(video.asset), null)
  await type(page, 'Fin lost')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Fin lost' })
  await page.waitForTimeout(800)
  await reload()
  assert.deepEqual(await titleStored(video.asset), { text: 'Fin lost' })
  await expect(field(page)).toHaveValue('Fin lost')
})

test('what was typed in both views is kept, the last of it last', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, versions, reload } = await open(t, video)
  await type(page, 'Grove')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await type(page, 'Forest')
  await pick(page, versions[0][1])
  // Stored as it was left, before the save is done.
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Forest' })
  await watchedOnly(page)
  await gate('open')
  await saves(video.asset, 3)
  await editable(page)
  await expect(field(page)).toHaveValue('Forest')
  await type(page, 'Reed')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Reed' })
  // The editor that is gone writes nothing over it.
  await page.waitForTimeout(1200)
  await reload()
  assert.deepEqual(await titleStored(video.asset), { text: 'Reed' })
  await expect(field(page)).toHaveValue('Reed')
})

test('another version starts from what was just typed, not from what was stored before it', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, versions, reload } = await open(t, video)
  await type(page, 'Bay before')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Bay before' })
  await type(page, 'Bay saved')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await type(page, 'Bay later')
  await pick(page, versions[0][1])
  await gate('open')
  await saves(video.asset, 3)
  await editable(page)
  await expect(field(page)).toHaveValue('Bay later')
  await page.locator('[data-look="neon"]').click()
  await expect.poll(async () => (await titleStored(video.asset))?.look).toBe('neon')
  // With nothing being saved it is no different.
  await type(page, 'Bay last')
  await pick(page, versions[1][1])
  await expect(field(page)).toHaveValue('Bay last')
  await reload()
  const draft = await titleStored(video.asset)
  assert.deepEqual([draft.text, draft.look], ['Bay last', 'neon'])
  await expect(field(page)).toHaveValue('Bay last')
})

test('a save that fails leaves everything, and the other versions can be changed again', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, versions, reload } = await open(t, video)
  await type(page, 'Not saved')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await pick(page, versions[0][1])
  await watchedOnly(page)
  await gate('fail')
  await editable(page)
  await gate('open')
  await expect(field(page)).toHaveValue('Not saved')
  await reload()
  assert.equal((await api(`video/${video.asset}`)).versions.length, 2)
  await expect(field(page)).toHaveValue('Not saved')
})

test('a save in one window leaves what was typed since in another', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const [one, two] = [await open(t, video), await open(t, video)]
  await type(one.page, 'From one')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'From one' })
  await gate('shut')
  await one.page.getByTestId('production-save').click()
  await expect(one.page.getByTestId('production-save')).toBeDisabled()
  await type(two.page, 'From two')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'From two' })
  await gate('open')
  await saves(video.asset, 3)
  await expect(one.page.getByTestId('production-save')).toHaveCount(0)
  await one.page.waitForTimeout(900)
  assert.deepEqual(await titleStored(video.asset), { text: 'From two' })
  // Nor does taking back in one what the other has written over.
  await type(one.page, 'One again')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'One again' })
  await type(two.page, 'Two again')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Two again' })
  await one.page.getByRole('button', { name: 'Discard' }).click()
  await one.page.waitForTimeout(900)
  assert.deepEqual(await titleStored(video.asset), { text: 'Two again' })
  await two.reload()
  await expect(field(two.page)).toHaveValue('Two again')
})

test('a name undone is not in a copy made at once', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, wire } = await open(t, video)
  await page.locator('[data-item="who"]').click()
  const name = page.getByRole('textbox', { name: 'Name', exact: true })
  await name.click()
  await page.keyboard.press('Control+a')
  await page.keyboard.type('Misty')
  await expect.poll(async () => (await stored(video.asset))?.overrides?.who?.element?.name).toBe('Misty')
  await page.waitForTimeout(500)
  wire.delay = 450
  await page.locator('[data-item="who"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+z')
  await page.waitForTimeout(30)
  await page.keyboard.press('Control+c')
  await page.keyboard.press('Control+d')
  const added = async () => Object.values((await stored(video.asset))?.added || {})
  await expect.poll(async () => (await added()).length).toBe(1)
  await expect(page.locator('[data-item^="lower-third-"]')).toHaveCount(1)
  await page.keyboard.press('Control+v')
  await expect.poll(async () => (await added()).length).toBe(2)
  assert.deepEqual((await added()).map(a => a.settings.name), ['Tina', 'Tina'])
})

test('looking at another version takes nothing off what is changed on this one', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, versions, reload } = await open(t, video)
  // Changed on the first version to just what the second has: over the second it is no change.
  await pick(page, versions[0][1])
  await expect(field(page)).toHaveValue('Night market')
  await type(page, 'Second')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Second' })
  await pick(page, versions[1][1])
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  await expect(field(page)).toHaveValue('Second')
  await pick(page, versions[0][1])
  await expect(page.getByTestId('production-save')).toBeVisible()
  await expect(field(page)).toHaveValue('Second')
  await reload()
  assert.deepEqual(await titleStored(video.asset), { text: 'Second' })
})
