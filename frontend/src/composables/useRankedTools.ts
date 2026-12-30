/**
 * The tools media can be sent to, best first (utils/toolRanking), from what
 * this profile puts through its tools (GET /api/tools/usage) and its open tabs.
 */
import axios from 'axios'
import { computed, ref, type Ref } from 'vue'
import { getApiBase } from '../apiConfig'
import { planToolHandoff } from '../utils/toolHandoff'
import { rankTools, type SendTarget, type ToolUsageRow } from '../utils/toolRanking'
import { getCurrentProfileId } from './useProfile'
import type { ProviderToolSummary } from './useProvidersApi'
import { useWorkingContext } from './useWorkingContext'
import { useWorkspaceTabs, type WorkspaceTab } from './useWorkspaceTabs'

const FRESH_MS = 60_000

const usage = ref<ToolUsageRow[]>([])
let loadedFor: string | null = null
let loadedAt = 0

/** Resolves once usage is current enough to rank by. If it can't load, lists offer one tool per job. */
export async function loadToolUsage(): Promise<void> {
  const profile = getCurrentProfileId()
  if (loadedFor === profile && Date.now() - loadedAt < FRESH_MS) return
  if (loadedFor !== profile) usage.value = []
  try {
    const { data } = await axios.get(`${getApiBase()}/tools/usage`)
    if (profile !== getCurrentProfileId()) return
    usage.value = Array.isArray(data) ? data : []
    loadedFor = profile
    loadedAt = Date.now()
  } catch (error) {
    console.warn('Failed to load tool usage:', error)
  }
}

export function useRankedTools(tools: Ref<ProviderToolSummary[]>, target: Ref<SendTarget>) {
  const { activeProjectId } = useWorkingContext()
  const { tabs } = useWorkspaceTabs()

  const eligible = computed(() => tools.value.filter(tool => planToolHandoff({
    tool, mediaTypes: target.value.mediaTypes, count: target.value.count,
  }).eligible))
  const ranked = computed(() => rankTools({
    tools: eligible.value,
    tabs: (tabs.value as WorkspaceTab[]).filter(tab => tab.type === 'tool' && (tab.projectId ?? null) === activeProjectId.value),
    usage: usage.value,
    target: target.value,
  }))
  return { eligible, ranked }
}
