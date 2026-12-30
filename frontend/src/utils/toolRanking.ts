/**
 * Which tools someone most likely wants for the media in hand.
 *
 * Two inputs decide it: what they put this kind of media through lately
 * (GET /api/tools/usage) and what the media already is. Someone with little
 * history gets one tool per job instead, the common jobs first.
 */
import type { ProviderToolSummary } from '../composables/useProvidersApi'
import type { WorkspaceTab } from '../composables/useWorkspaceTabs'
import type { MediaType } from './mediaTypes'
import { planToolHandoff } from './toolHandoff.ts'
import { formatTaskTypeAction, formatTaskTypeLabel, TASK_INPUT_MEDIA, TASK_TYPE_ORDER } from './taskTypeIcons.ts'

export type UsageSource = 'image' | 'video' | 'audio' | 'element'

export interface ToolUsageRow {
  tool_id: string
  task_type: string
  source: UsageSource
  weight: number
}

/** The media being sent, as far as ranking cares. */
export interface SendTarget {
  mediaTypes: MediaType[]
  count: number
  items?: Array<{ width?: number | null; height?: number | null; has_alpha?: boolean | null; generation_metadata?: string | null }>
}

/** One thing to send to: a tool, or one of its named tabs. */
export interface ToolEntry {
  key: string
  tool: ProviderToolSummary
  taskType: string
  label: string
  detail: string
  tab?: WorkspaceTab
}

export const SUGGESTED_TOOLS = 7
const MAX_NAMED_TABS = 3
// A tool that's open counts for a little even before it has been run.
const OPEN_WEIGHT = 1

// Jobs in the order worth offering someone with no history.
const JOB_ORDER = Array.from(new Set([
  'text-to-image', 'image-to-image', 'upscale-image', 'image-to-video', 'remove-background',
  'upscale-video', 'video-extend', 'video-to-video', ...TASK_TYPE_ORDER,
]))

export const taskTypesOf = (tool: ProviderToolSummary): string[] =>
  tool.task_types?.length ? tool.task_types : (tool.task_type ? [tool.task_type] : [])

function sourceOf(target: SendTarget): UsageSource {
  if (target.mediaTypes.includes('element')) return 'element'
  if (target.mediaTypes.includes('audio')) return 'audio'
  return target.mediaTypes.length > 0 && target.mediaTypes.every(type => type === 'video') ? 'video' : 'image'
}

function madeByTask(generationMetadata?: string | null): string | null {
  try {
    return generationMetadata ? JSON.parse(generationMetadata)?.task_type ?? null : null
  } catch {
    return null
  }
}

/** How much the media itself speaks for or against a job; 0 keeps it off the short list. */
function fit(taskType: string, target: SendTarget): number {
  const items = target.items ?? []
  if (!items.length) return 1
  const pixels = Math.max(...items.map(item => (item.width ?? 0) * (item.height ?? 0)))
  if (taskType === 'upscale-image' || taskType === 'upscale-video') {
    if (items.every(item => madeByTask(item.generation_metadata) === taskType)) return 0
    if (pixels > 8_000_000) return 0 // Already 4K.
    if (taskType === 'upscale-video' && pixels > 0 && pixels < 600_000) return 2
  }
  if (taskType === 'remove-background') {
    if (items.every(item => madeByTask(item.generation_metadata) === taskType)) return 0
    if (items.every(item => item.has_alpha)) return 0.3
  }
  if (taskType === 'reference-to-video' && target.count > 1) return 3
  return 1
}

export interface RankedTools {
  /** Every tool that takes this media, best first. */
  all: ToolEntry[]
  /** The short list, with the named tabs that belong to it. */
  suggested: ToolEntry[]
}

export function rankTools({ tools, tabs = [], usage = [], target }: {
  /** Tools that can take the target (planToolHandoff). */
  tools: ProviderToolSummary[]
  /** Open tool tabs in the current project. */
  tabs?: WorkspaceTab[]
  usage?: ToolUsageRow[]
  target: SendTarget
}): RankedTools {
  const source = sourceOf(target)
  const weights = new Map<string, Map<string, number>>()
  for (const row of usage) {
    if (row.source !== source) continue
    const byTask = weights.get(row.tool_id) ?? new Map<string, number>()
    byTask.set(row.task_type, (byTask.get(row.task_type) ?? 0) + row.weight)
    weights.set(row.tool_id, byTask)
  }
  const nameCounts = new Map<string, number>()
  for (const tool of tools) nameCounts.set(tool.name, (nameCounts.get(tool.name) ?? 0) + 1)
  const openTools = new Set(tabs.map(tab => tab.entityId))

  const scored = tools.flatMap(tool => {
    // A tool with several jobs is offered for the one it's used for most.
    const byTask = weights.get(tool.full_tool_id)
    const used = [...(byTask ?? [])].sort((a, b) => b[1] - a[1]).map(([task]) => task)
    const plan = (requestedTaskType?: string) =>
      planToolHandoff({ tool, mediaTypes: target.mediaTypes, count: target.count, requestedTaskType })
    const taskType = used.find(task => plan(task).eligible) ?? plan().taskType
    if (!taskType) return []
    const weight = [...(byTask?.values() ?? [])].reduce((sum, value) => sum + value, 0)
      + (openTools.has(tool.full_tool_id) ? OPEN_WEIGHT : 0)
    const suits = fit(taskType, target)
    const job = formatTaskTypeAction(taskType)
    const entry: ToolEntry = {
      key: tool.full_tool_id, tool, taskType, label: tool.name,
      detail: (nameCounts.get(tool.name) ?? 0) > 1 ? `${job} · ${tool.provider_name}` : job,
    }
    return [{ entry, score: weight * suits, suits }]
  }).sort((a, b) => b.score - a.score || a.entry.label.localeCompare(b.entry.label))

  const picked = scored.filter(({ score }) => score >= 0.25).slice(0, SUGGESTED_TOOLS)
  if (picked.length < SUGGESTED_TOOLS) {
    // Jobs that take this media as it is come before ones that take a frame of it.
    const takes = (task: string) => source === 'element' || !!TASK_INPUT_MEDIA[task]?.includes(source)
    const covered = new Set(picked.map(({ entry }) => entry.taskType))
    for (const task of JOB_ORDER) {
      if (picked.length >= SUGGESTED_TOOLS) break
      if (covered.has(task) || !takes(task)) continue
      const first = scored.find(({ entry, suits }) => entry.taskType === task && suits >= 0.25)
      if (first) picked.push(first)
    }
  }

  // sendToTool never picks a named tab on its own, so each gets a row, just
  // above its tool.
  const named = tabs.filter(tab => tab.customName && tab.instanceId)
    .sort((a, b) => (b.lastActivatedAt ?? 0) - (a.lastActivatedAt ?? 0))
  const withTabs = (list: typeof scored, limit = Infinity): ToolEntry[] => {
    const shown = named.slice(0, limit)
    const rowsFor = (item: typeof scored[number]) => shown
      .filter(tab => tab.entityId === item.entry.tool.full_tool_id)
      .map(tab => ({ ...item.entry, key: tab.id, tab, label: tab.customName!, detail: item.entry.tool.name }))
    const listed = new Set(list)
    return [
      ...list.flatMap(item => [...rowsFor(item), item.entry]),
      ...scored.filter(item => !listed.has(item)).flatMap(rowsFor),
    ]
  }
  return { all: withTabs(scored), suggested: withTabs(picked, MAX_NAMED_TABS) }
}

/** Entries whose name, job or provider contains what's typed, best first. */
export function searchTools(entries: ToolEntry[], query: string): ToolEntry[] {
  const q = query.trim().toLowerCase()
  if (!q) return entries
  return entries.filter(({ tool, label }) => [
    label, tool.name, tool.provider_name,
    ...taskTypesOf(tool).flatMap(task => [formatTaskTypeAction(task), formatTaskTypeLabel(task)]),
  ].some(text => text?.toLowerCase().includes(q)))
}
