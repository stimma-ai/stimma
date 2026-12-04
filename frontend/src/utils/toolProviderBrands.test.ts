import assert from 'node:assert/strict'
import test from 'node:test'

import { DEFAULT_COMFYUI_STP_URL, comfyUIStpUrl, toolProviderHost, isComfyUIProvider, isDrawThingsProvider, nextComfyUIIdentity, nextDrawThingsIdentity, preserveConnectingToolProviderStatuses, toolProviderUpdateStartsConnection } from './toolProviderBrands.ts'

test('recognizes existing and guided ComfyUI providers', () => {
  assert.equal(isComfyUIProvider({ id: 'comfyui', name: 'ComfyUI' }), true)
  assert.equal(isComfyUIProvider({ id: 'comfyui-2', name: 'Render workstation' }), true)
  assert.equal(isComfyUIProvider({ id: 'tool-lab', name: 'Tool lab' }), false)
  assert.equal(DEFAULT_COMFYUI_STP_URL, 'ws://localhost:8188/stp-v1')
})

test('assigns stable names without asking during guided setup', () => {
  assert.deepEqual(nextComfyUIIdentity([]), { id: 'comfyui', name: 'ComfyUI' })
  assert.deepEqual(
    nextComfyUIIdentity([{ id: 'comfyui' }, { id: 'comfyui-2' }]),
    { id: 'comfyui-3', name: 'ComfyUI 3' },
  )
})

test('identifies updates that start a provider connection', () => {
  assert.equal(toolProviderUpdateStartsConnection({ enabled: true }), true)
  assert.equal(toolProviderUpdateStartsConnection({ url: 'ws://localhost:8188/stp-v1' }), true)
  assert.equal(toolProviderUpdateStartsConnection({ auth_token: 'secret' }), true)
  assert.equal(toolProviderUpdateStartsConnection({ enabled: false }), false)
  assert.equal(toolProviderUpdateStartsConnection({ name: 'Render box' }), false)
})

test('does not regress an optimistic connection during an intermediate refresh', () => {
  assert.deepEqual(
    preserveConnectingToolProviderStatuses(
      [{ id: 'comfyui', status: 'connecting', enabled: true }],
      [{ id: 'comfyui', status: 'disconnected', enabled: true, url: 'ws://localhost:8188/stp-v1' }],
    ),
    [{ id: 'comfyui', status: 'connecting', enabled: true, url: 'ws://localhost:8188/stp-v1' }],
  )
  assert.equal(
    preserveConnectingToolProviderStatuses(
      [{ id: 'comfyui', status: 'connecting', enabled: true }],
      [{ id: 'comfyui', status: 'error', enabled: true }],
    )[0].status,
    'error',
  )
})

test('identifies the bundled Draw Things engine by its sidecar, never by name', () => {
  assert.equal(isDrawThingsProvider({ id: 'drawthings', name: 'Draw Things', sidecar: 'drawthings' }), true)
  assert.equal(isDrawThingsProvider({ id: 'drawthings', name: 'Draw Things' }), false)
  assert.equal(isDrawThingsProvider({ id: 'mine', name: 'Draw Things', sidecar: null }), false)
  assert.equal(isDrawThingsProvider(null), false)
})

test('assigns a stable id for the bundled engine', () => {
  assert.deepEqual(nextDrawThingsIdentity([]), { id: 'drawthings', name: 'Draw Things' })
  assert.deepEqual(nextDrawThingsIdentity([{ id: 'drawthings' }]), { id: 'drawthings-2', name: 'Draw Things 2' })
})

test('keeps a just-created provider until the backend reports it', () => {
  const previous = [{ id: 'drawthings', status: 'connecting', enabled: true }]
  assert.deepEqual(preserveConnectingToolProviderStatuses(previous, []), previous)
  assert.deepEqual(preserveConnectingToolProviderStatuses([{ id: 'old', status: 'connected' }], []), [])
})

test('ComfyUI addresses become the extension socket', () => {
  assert.equal(comfyUIStpUrl(''), DEFAULT_COMFYUI_STP_URL)
  assert.equal(comfyUIStpUrl('localhost:8188'), 'ws://localhost:8188/stp-v1')
  assert.equal(comfyUIStpUrl('http://renderbox:8188/'), 'ws://renderbox:8188/stp-v1')
  assert.equal(comfyUIStpUrl('https://renderbox:8188'), 'wss://renderbox:8188/stp-v1')
  assert.equal(comfyUIStpUrl('ws://renderbox:9000/custom'), 'ws://renderbox:9000/custom')
  assert.equal(toolProviderHost('ws://renderbox:8188/stp-v1'), 'renderbox:8188')
})
