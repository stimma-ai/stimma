/**
 * Checking a generation-tool server before it's added: ComfyUI or any STP
 * server. Nothing is saved by a check; the caller adds the provider when it
 * connects. Used by Settings' add form and by the setup flow's ComfyUI row.
 */
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { formatToolProviderConnectionError, type ToolProviderError } from '../utils/toolProviderErrors'

export interface ToolProviderConfig {
  id: string
  name: string
  type: 'websocket' | 'stdio'
  url?: string
  auth_token?: string
  command?: string
  args?: string[]
  working_dir?: string
}

export type ToolProviderCheck =
  | { ok: true; toolCount: number | null }
  | { ok: false; failure: ToolProviderError }

export async function checkToolProvider(candidate: ToolProviderConfig): Promise<ToolProviderCheck> {
  try {
    const body: Record<string, unknown> = { type: candidate.type }
    for (const key of ['url', 'auth_token', 'command', 'args', 'working_dir'] as const) {
      if (candidate[key] !== undefined) body[key] = candidate[key]
    }
    const { data } = await axios.post(`${getApiBase()}/tools/test-connection`, body)
    if (data?.success !== true) return { ok: false, failure: formatToolProviderConnectionError(data?.error, candidate.url) }
    return { ok: true, toolCount: data.tool_count ?? null }
  } catch (error: any) {
    return { ok: false, failure: formatToolProviderConnectionError(error?.response?.data?.detail || error?.message, candidate.url) }
  }
}
