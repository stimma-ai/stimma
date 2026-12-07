import axios from 'axios'
import { getApiBase } from '../apiConfig'
import type { AgentTraceResponse, ImproverTraceResponse } from './llmDebugTrace'

export async function fetchAgentTrace(
  scopeKey: string,
  profileId?: string | null,
  signal?: AbortSignal,
): Promise<AgentTraceResponse> {
  const { data } = await axios.get<AgentTraceResponse>(`${getApiBase()}/prompt/assistant/trace`, {
    ...(profileId !== undefined ? { profileId: profileId ?? '' } : {}),
    params: { scope_key: scopeKey },
    ...(signal ? { signal } : {}),
  } as any)
  return data
}

export async function fetchImproverTrace(
  scopeKey: string,
  profileId?: string | null,
  signal?: AbortSignal,
): Promise<ImproverTraceResponse> {
  const { data } = await axios.get<ImproverTraceResponse>(`${getApiBase()}/prompt/improver/trace`, {
    ...(profileId !== undefined ? { profileId: profileId ?? '' } : {}),
    params: { scope_key: scopeKey },
    ...(signal ? { signal } : {}),
  } as any)
  return data
}
