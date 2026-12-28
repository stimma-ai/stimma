export interface SettingSearchHit {
  section: string
  sectionLabel: string
  label: string
  keywords: string
  target?: string
}

// User-facing labels and synonyms only; never index configured paths, keys or
// account data. Targets are explicit anchors, SettingRow labels or headings in the section.
const entries: Array<[string, string, Array<[string, string, string?]>]> = [
  ['folders', 'Folders', [['Folders', 'sources source folder watch scan rescan import storage']]],
  ['markers', 'Markers', [['Markers', 'tags labels colors icons auto mark']]],
  ['wildcards', 'Prompt variables', [['Wildcards', 'random prompt variables substitutions', 'prompt-wildcards'], ['Segments', 'fixed prompt text blocks substitutions', 'prompt-segments']]],
  ['agent', 'Agent', [['Models', 'agent model reasoning'], ['Default instructions', 'system prompt instructions'], ['Memory', 'remember memories'], ['Tool permissions', 'permissions approval tools']]],
  ['mcp', 'MCP', [['MCP', 'model context protocol integrations clients'], ['Agents that can use Stimma', 'mcp server direct connections remote computers port key claude code codex'], ['Tools Stimma can use', 'mcp servers tools connect add token command agent notifications']]],
  ['account', 'Stimma account', [['Stimma account', 'sign in login credits balance subscription billing cloud shared links shares revoke', 'stimma-account']]],
  ['server', 'Stimma server', [['Stimma server', 'devices pairing remote headless connection'], ['Enable server', 'enable server network access']]],
  ['tools', 'Generation tools', [['Generation tools', 'providers comfyui draw things local tools connection']]],
  ['ai-services', 'AI connections', [['AI connections', 'chat models llm claude chatgpt antigravity local models ollama lm studio vllm api key openai anthropic openrouter provider endpoints']]],
  ['model-preferences', 'Preferences', [['Theme', 'appearance dark light system theme'], ['Image generation previews', 'live image preview'], ['Video generation previews', 'live video preview']]],
  ['profiles', 'Profiles', [['Profiles', 'profile create rename delete pin lock password']]],
  ['background', 'Background work', [['Face detection', 'face recognition faces analysis'], ['Visual indexing', 'clip semantic visual search indexing']]],
  ['stimpacks', 'Stimpacks', [['Stimpacks', 'skills install marketplace library extensions']]],
  ['privacy', 'Privacy', [['Privacy', 'privacy lockdown feedback sharing telemetry analytics']]],
  ['updates', 'About', [['About', 'version updates release channel downloads license attribution', 'about-build']]],
]

export function searchSettings(query: string): SettingSearchHit[] {
  const tokens = query.toLocaleLowerCase().trim().split(/\s+/).filter(Boolean)
  if (!tokens.length) return []
  return entries.flatMap(([section, sectionLabel, settings]) => settings.map(([label, keywords, target]) => ({ section, sectionLabel, label, keywords, target })))
    .filter(hit => tokens.every(token => `${hit.sectionLabel} ${hit.label} ${hit.keywords}`.toLocaleLowerCase().includes(token)))
}
