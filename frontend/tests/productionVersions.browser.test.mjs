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
            newest = await bundle.load_production_source(s, rows[-1].primary_media_id, 'default')
            return {'asset': asset_id, 'versions': [[r.id, r.primary_media_id] for r in rows], 'draft': await bundle.get_draft(s, asset_id),
                    'saved': newest['edits']}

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

test('what is typed while a version is saved is stored as it is typed', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, reload } = await open(t, video)
  await type(page, 'Snow clicked')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await type(page, 'Snow later')
  await page.waitForTimeout(1750)
  assert.deepEqual(await titleStored(video.asset), { text: 'Snow later' })
  // Reloaded in the middle of it, and again when it is done.
  await reload()
  await expect(field(page)).toHaveValue('Snow later')
  await gate('open')
  await saves(video.asset, 3)
  await reload()
  await expect(field(page)).toHaveValue('Snow later')
  assert.deepEqual((await api(`video/${video.asset}`)).saved.overrides.title, { text: 'Snow clicked' })
  await expect(page.getByTestId('production-save')).toBeVisible()
})

test('what was saved does not come back as unsaved, and a step back over the save is stored', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, reload } = await open(t, video)
  await type(page, 'Kept')
  await page.locator('[data-look="neon"]').click()
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  // Another look, and back to the one being saved: written both times, and in the end no change.
  await page.locator('[data-look="pill"]').click()
  await expect.poll(async () => (await titleStored(video.asset))?.look).toBe('pill')
  await page.getByTestId('production-undo').click()
  await expect.poll(async () => (await titleStored(video.asset))?.look).toBe('neon')
  await gate('open')
  await saves(video.asset, 3)
  await reload()
  await expect(field(page)).toHaveValue('Kept')
  await expect(page.getByTestId('production-save')).toHaveCount(0)
  // Saved again with the words taken back while it is: they are back after it, here and in the draft.
  await type(page, 'Second thoughts')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await page.getByTestId('production-undo').click()
  await expect.poll(async () => (await titleStored(video.asset))?.text).toBe('Kept')
  await gate('open')
  await saves(video.asset, 4)
  await expect(field(page)).toHaveValue('Kept')
  await reload()
  await expect(field(page)).toHaveValue('Kept')
  await expect(page.getByTestId('production-save')).toBeVisible()
  assert.equal((await api(`video/${video.asset}`)).saved.overrides.title.text, 'Second thoughts')
})

test('a window that kept typing while it saved leaves what another typed after that', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const [a, b] = [await open(t, video), await open(t, video)]
  await type(a.page, 'Lake version')
  await gate('shut')
  await a.page.getByTestId('production-save').click()
  await expect(a.page.getByTestId('production-save')).toBeDisabled()
  await type(a.page, 'Lake earlier')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Lake earlier' })
  await type(b.page, 'Lake window')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Lake window' })
  await gate('open')
  await saves(video.asset, 3)
  await a.page.waitForTimeout(1500)
  assert.deepEqual(await titleStored(video.asset), { text: 'Lake window' })
  await b.reload()
  await expect(field(b.page)).toHaveValue('Lake window')
  await a.reload()
  await expect(field(a.page)).toHaveValue('Lake window')
})

test('a copy still on its way is in the file and the version', { timeout: 120000 }, async t => {
  const video = await newVideo()
  const { page, wire } = await open(t, video)
  wire.delay = 480
  const added = async asset => Object.values((await api(`video/${asset}`)).saved.added || {}).map(a => a.text)
  // Duplicated right after a change, and at once downloaded.
  await type(page, 'Twice')
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await saves(video.asset, 3)
  assert.deepEqual(await added(video.asset), ['Twice'])
  // Pasted, and Done.
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  await page.waitForTimeout(1200)
  await page.locator('[data-item="title"]').click()
  await type(page, 'Thrice')
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+c')
  await page.keyboard.press('Control+v')
  await page.getByTestId('production-done').click()
  await saves(video.asset, 4)
  assert.deepEqual((await added(video.asset)).sort(), ['Thrice', 'Twice'])
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
  // One that cannot be had is left out, and the rest goes on.
  await page.getByTestId('production-edit').click()
  await page.locator('[data-item="title"]').click()
  await page.waitForTimeout(1200)
  await type(page, 'Alone')
  await page.route('**/timeline', route => route.abort())
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.getByTestId('production-save').click()
  await saves(video.asset, 5)
  const { saved } = await api(`video/${video.asset}`)
  assert.deepEqual([saved.overrides.title.text, Object.keys(saved.added).length], ['Alone', 2])
  assert.ok((await page.evaluate(() => window.stage.toasts())).some(m => m.startsWith("Couldn't copy")))
})

test('a new video has the copy still on its way and what was typed meanwhile, and the original neither', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, wire } = await open(t, video)
  await type(page, 'Copied')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Copied' })
  await type(page, 'Copied twice')
  wire.delay = 480
  await gate('shut')
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.getByTestId('production-save-more').click()
  await page.getByText('Save as a new video', { exact: true }).click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await expect(page.locator('[data-item="title"]')).toHaveAttribute('aria-pressed', 'false')
  await page.locator('[data-item="title"]').click()
  await type(page, 'Typed on')
  await expect.poll(async () => (await titleStored(video.asset))?.text).toBe('Typed on')
  await gate('open')
  await expect.poll(() => page.evaluate(() => window.stage.saved.length), { timeout: 20000 }).toBe(1)
  const asset = await page.evaluate(() => window.stage.saved[0].asset_id)
  assert.notEqual(asset, video.asset)
  const made = (await api(`video/${asset}`)).saved
  assert.deepEqual([made.overrides.title.text, Object.values(made.added).map(a => a.text)], ['Copied twice', ['Copied twice']])
  await expect.poll(() => titleStored(asset)).toEqual({ text: 'Typed on' })
  await expect.poll(() => stored(video.asset)).toBe(null)
  assert.equal((await api(`video/${video.asset}`)).versions.length, 2)
})

test('what is changed after Download was clicked during a save is kept', { timeout: 120000 }, async t => {
  const video = await newVideo()
  const { page, reload } = await open(t, video)
  await type(page, 'First')
  await gate('shut')
  await page.getByTestId('production-save').click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await type(page, 'Second')
  await page.locator('[data-look="neon"]').click()
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  // Changed again: other words, and the look taken back.
  await page.getByTestId('production-undo').click()
  await type(page, 'Third')
  await expect.poll(async () => (await titleStored(video.asset))?.text).toBe('Third')
  await page.waitForTimeout(700)
  await gate('open')
  await saves(video.asset, 4)
  const { saved } = await api(`video/${video.asset}`)
  assert.deepEqual([saved.overrides.title.text, saved.overrides.title.look], ['Second', 'neon'])
  await expect(page.getByTestId('production-save')).toBeEnabled()
  await expect(field(page)).toHaveValue('Third')
  await reload()
  await expect(field(page)).toHaveValue('Third')
  await expect(page.getByTestId('production-save')).toBeVisible()
  await expect(page.locator('[data-look="neon"]')).toHaveAttribute('aria-pressed', 'false')
  // Saved whole, it is let go of.
  await page.getByTestId('production-save').click()
  await saves(video.asset, 5)
  await expect.poll(() => stored(video.asset)).toBe(null)
})

test('a copy that is never answered is given up, and saving goes on', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page } = await open(t, video)
  await page.route('**/timeline', () => {})
  await type(page, 'Unanswered')
  await page.getByRole('button', { name: 'Duplicate' }).click()
  await page.getByTestId('production-save').click()
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await saves(video.asset, 3)
  const { saved } = await api(`video/${video.asset}`)
  assert.deepEqual([saved.overrides.title.text, Object.keys(saved.added || {})], ['Unanswered', []])
  assert.ok((await page.evaluate(() => window.stage.toasts())).some(m => m.startsWith("Couldn't copy")))
  await expect.poll(() => page.evaluate(() => window.stage.saved.length)).toBe(1)
  // Nothing is held any more.
  await page.locator('[data-item="title"]').click()
  await type(page, 'After it')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'After it' })
  await page.getByTestId('production-done').click()
  await saves(video.asset, 4)
  await expect(page.getByTestId('production-stage')).toHaveAttribute('data-mode', 'watch')
})

test('nothing is changed between asking for a copy and its coming', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page, wire } = await open(t, video)
  await type(page, 'Pasted')
  wire.delay = 1500
  await page.locator('[data-item="title"]').click()
  await page.getByTestId('production-stage').hover()
  await page.keyboard.press('Control+c')
  await page.keyboard.press('Control+v')
  await page.getByTestId('production-save').click()
  // A step back, and a part taken out: neither gets into what was asked to be saved.
  await page.keyboard.press('Control+z')
  await page.keyboard.press('Delete')
  await saves(video.asset, 3)
  const { saved } = await api(`video/${video.asset}`)
  assert.equal(saved.overrides.title.text, 'Pasted')
  assert.equal(saved.overrides.title.hidden, undefined)
  assert.deepEqual(Object.values(saved.added || {}).map(a => a.text), ['Pasted'])
})

test('a new video that cannot store what was typed meanwhile leaves it with the original', { timeout: 90000 }, async t => {
  const video = await newVideo()
  const { page } = await open(t, video)
  await type(page, 'Made anew')
  await gate('shut')
  await page.getByTestId('production-save-more').click()
  await page.getByText('Save as a new video', { exact: true }).click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await type(page, 'Only here')
  await expect.poll(() => titleStored(video.asset)).toEqual({ text: 'Only here' })
  let shut = true
  await page.route('**/draft*', route => (shut && route.request().method() === 'PUT' && !route.request().url().includes(`/assets/${video.asset}/`) ? route.abort() : route.fallback()))
  await gate('open')
  await expect.poll(() => page.evaluate(() => window.stage.saved.length), { timeout: 20000 }).toBe(1)
  const asset = await page.evaluate(() => window.stage.saved[0].asset_id)
  await page.waitForTimeout(1000)
  assert.deepEqual(await titleStored(video.asset), { text: 'Only here' })
  shut = false
  await expect.poll(() => titleStored(asset), { timeout: 15000 }).toEqual({ text: 'Only here' })
})

test('a look taken back after Download was clicked does not come back in a new video', { timeout: 120000 }, async t => {
  const video = await newVideo()
  const { page } = await open(t, video)
  await type(page, 'Made anew')
  await gate('shut')
  await page.getByTestId('production-save-more').click()
  await page.getByText('Save as a new video', { exact: true }).click()
  await expect(page.getByTestId('production-save')).toBeDisabled()
  await page.locator('[data-look="neon"]').click()
  await page.getByRole('button', { name: 'Download', exact: true }).click()
  await page.getByTestId('production-undo').click()
  await page.waitForTimeout(700)
  await gate('open')
  await expect.poll(() => page.evaluate(() => window.stage.saved.length), { timeout: 20000 }).toBe(2)
  const asset = await page.evaluate(() => window.stage.saved.at(-1).asset_id)
  assert.notEqual(asset, video.asset)
  assert.equal((await api(`video/${asset}`)).saved.overrides.title.look, 'neon')
  await page.waitForTimeout(1000)
  // Opened again: the words as saved, and the look still taken back.
  const again = await open(t, { ...video, asset })
  await expect(field(again.page)).toHaveValue('Made anew')
  await expect(again.page.locator('[data-look="neon"]')).toHaveAttribute('aria-pressed', 'false')
  await expect(again.page.getByTestId('production-save')).toBeVisible()
  // With nothing left over there is nothing to store.
  const third = await newVideo()
  const plain = await open(t, third)
  const puts = []
  plain.page.on('request', r => { if (r.method() === 'PUT' && r.url().includes('/draft')) puts.push(r.url()) })
  await type(plain.page, 'Plain')
  await plain.page.getByTestId('production-save-more').click()
  await plain.page.getByText('Save as a new video', { exact: true }).click()
  await expect.poll(() => plain.page.evaluate(() => window.stage.saved.length), { timeout: 20000 }).toBe(1)
  const copy = await plain.page.evaluate(() => window.stage.saved[0].asset_id)
  await plain.page.waitForTimeout(1200)
  assert.deepEqual([await stored(copy), await stored(third.asset)], [null, null])
  assert.deepEqual(puts.filter(u => u.includes(`/assets/${copy}/`)), [])
})
