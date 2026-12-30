import assert from 'node:assert/strict'
import test from 'node:test'
import { rankTools, searchTools, type SendTarget, type ToolUsageRow } from './toolRanking.ts'

const tool = (name: string, ...task_types: string[]) => ({
  full_tool_id: `p:${name}`, tool_id: name, name, task_type: task_types[0], task_types,
  provider_id: 'p', provider_name: 'Provider', metadata: {}, availability: 'available' as const,
})
const TOOLS = [
  tool('Editor A', 'image-to-image'), tool('Editor B', 'image-to-image'), tool('Enlarge', 'upscale-image'),
  tool('Cutter', 'remove-background'), tool('Animate', 'image-to-video'), tool('Painter', 'image-to-image', 'inpaint-image'),
]
const used = (name: string, task_type: string, weight: number, source: ToolUsageRow['source'] = 'image'): ToolUsageRow =>
  ({ tool_id: `p:${name}`, task_type, source, weight })
const image = (item: object = {}): SendTarget => ({ mediaTypes: ['image'], count: 1, items: [{ width: 1024, height: 1024, ...item }] })
const names = (entries: Array<{ label: string }>) => entries.map(entry => entry.label)
const tab = (name: string, customName?: string, lastActivatedAt = 0) => ({
  id: `tab-${customName ?? name}`, type: 'tool' as const, entityId: `p:${name}`, pinned: false, displayOrder: 0,
  displayName: name, customName, instanceId: '1', lastActivatedAt,
})

test('what you use on this kind of media comes first; the rest of the list covers other jobs', () => {
  const usage = [used('Editor B', 'image-to-image', 3), used('Enlarge', 'upscale-image', 9), used('Editor A', 'image-to-image', 50, 'video')]
  assert.deepEqual(names(rankTools({ tools: TOOLS, usage, target: image() }).suggested), ['Enlarge', 'Editor B', 'Animate', 'Cutter', 'Painter'])
})

test('with no history there is one tool per job, common jobs first', () => {
  assert.deepEqual(names(rankTools({ tools: TOOLS, target: image() }).suggested), ['Editor A', 'Enlarge', 'Animate', 'Cutter', 'Painter'])
  // Painter is an editor too; here it stands for the job nothing else does.
  assert.equal(rankTools({ tools: TOOLS, target: image() }).suggested[4].taskType, 'inpaint-image')
})

test('a flexible tool is left for the job only it can do', () => {
  const { suggested } = rankTools({ tools: [tool('All rounder', 'image-to-image', 'inpaint-image'), tool('Editor', 'image-to-image')], target: image() })
  assert.deepEqual(suggested.map(entry => [entry.label, entry.taskType]), [['Editor', 'image-to-image'], ['All rounder', 'inpaint-image']])
})

test('a clip is offered tools that take clips, and frame tools only when there are none', () => {
  const clip: SendTarget = { mediaTypes: ['video'], count: 1, items: [{ width: 1280, height: 720 }] }
  assert.deepEqual(names(rankTools({ tools: [...TOOLS, tool('Clip Enlarge', 'upscale-video')], target: clip }).suggested), ['Clip Enlarge'])
  assert.deepEqual(names(rankTools({ tools: [TOOLS[0]], target: clip }).suggested), ['Editor A'])
})

test('a job the media is already past drops off the short list but stays in the full one', () => {
  const usage = [used('Enlarge', 'upscale-image', 9), used('Cutter', 'remove-background', 9)]
  const big = rankTools({ tools: TOOLS, usage, target: image({ width: 6000, height: 4000 }) })
  assert.ok(!names(big.suggested).includes('Enlarge'))
  assert.ok(names(big.all).includes('Enlarge'))
  const cut = rankTools({ tools: TOOLS, usage, target: image({ generation_metadata: '{"task_type":"remove-background"}' }) })
  assert.ok(!names(cut.suggested).includes('Cutter'))
  assert.ok(names(cut.all).includes('Cutter'))
})

test('a tool with several jobs is offered for the one it is used for', () => {
  const [first] = rankTools({ tools: TOOLS, usage: [used('Painter', 'inpaint-image', 4)], target: image() }).suggested
  assert.deepEqual([first.label, first.taskType, first.detail], ['Painter', 'inpaint-image', 'Inpaint'])
})

test('a named tab has its own row above its tool, and an unnamed one does not', () => {
  const { suggested } = rankTools({ tools: TOOLS, usage: [used('Enlarge', 'upscale-image', 9), used('Editor B', 'image-to-image', 3)],
    tabs: [tab('Editor B', 'Outfits'), tab('Enlarge')], target: image() })
  assert.deepEqual(names(suggested).slice(0, 3), ['Enlarge', 'Outfits', 'Editor B'])
  assert.equal(suggested[1].tab?.id, 'tab-Outfits')
  assert.equal(suggested[1].detail, 'Editor B')
})

test('an open tab settles which unused tool stands for its job, without adding a second', () => {
  const { suggested } = rankTools({ tools: TOOLS, tabs: [tab('Editor B'), tab('Editor A', 'Outfits')], target: image() })
  assert.deepEqual(names(suggested), ['Outfits', 'Editor A', 'Enlarge', 'Animate', 'Cutter', 'Painter'])
  assert.deepEqual(names(rankTools({ tools: TOOLS, tabs: [tab('Editor B')], target: image() }).suggested), ['Editor B', 'Enlarge', 'Animate', 'Cutter', 'Painter'])
})

test('two providers of one tool name are told apart', () => {
  const twin = { ...tool('Enlarge', 'upscale-image'), full_tool_id: 'q:Enlarge', provider_id: 'q', provider_name: 'Other' }
  const { all } = rankTools({ tools: [...TOOLS, twin], target: image() })
  assert.deepEqual(all.filter(entry => entry.label === 'Enlarge').map(entry => entry.detail).sort(), ['Upscale · Other', 'Upscale · Provider'])
})

test('search finds a tool by what it does, not only its name', () => {
  const { all } = rankTools({ tools: TOOLS, target: image() })
  assert.deepEqual(names(searchTools(all, 'background')), ['Cutter'])
  assert.deepEqual(names(searchTools(all, 'enl')), ['Enlarge'])
})

test('a tool found by its other job is sent for that job, and only for jobs that take the media', () => {
  const both = tool('Flux', 'image-to-image', 'inpaint-image', 'text-to-image')
  const { all } = rankTools({ tools: [both], target: image() })
  assert.deepEqual(searchTools(all, 'inpaint').map(entry => [entry.taskType, entry.detail]), [['inpaint-image', 'Inpaint']])
  assert.deepEqual(searchTools(all, 'flux').map(entry => entry.taskType), ['image-to-image'])
  assert.deepEqual(searchTools(all, 'generate image'), [])
})
