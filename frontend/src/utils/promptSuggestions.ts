/**
 * The shapes of Fluent's Suggest answer, and the pure checks on them (the composable that
 * asks is composables/usePromptSuggestions.ts).
 *
 * phrases  words the user wrote worth changing from picture to picture: underlined in the
 *          text, and a chip named by Suggest's label. Add Detail keeps the words and wraps them
 *          in brackets ("Add Detail: dog"); Add Variety writes their kind in their place, in
 *          brackets ("Add Variety: hairstyle").
 * adds     something good prompts state and this one leaves to the image model's habits,
 *          written in as a new slot ("+ Face", "+ Camera", "+ Light", "+ Setting", "+ Time of day"),
 *          at most three at once.
 */

/** 'detail' (Add Detail): every picture keeps the words, each a specific one of them. 'any'
    (Add Variety): the words become one of their kind and the others come in. */
export type PhraseWay = 'detail' | 'any'

/** A phrase worth changing. `kind` names what it is ("hairstyle" for "short bob"), "" when
    unknown; `mode` 'one' when it names one specific thing (the Eiffel Tower, seen new ways);
    `label` one or two words naming the thing, for its chip ("dog" for "scruffy old dog"). */
export interface SuggestedPhrase { from: number; to: number; text: string; kind: string; way: PhraseWay; mode: 'one' | 'kind'; label: string }
/** A slot to write in: `text` (holding the slot) goes in at `at`, an offset into the prompt the
    answer is for. */
/** `order`: adds placed at the same point go in this order (a face before the camera). `then`:
    its words when it follows another add written at its place. `unless`: slot words that make it
    moot (a camera draws its own light). */
export interface SuggestedAdd { key: string; label: string; at: number; text: string; order?: number; then?: string; unless?: string[] }
/** `loading`: an answer is on its way for the text as it stands. */
export interface Suggestions { phrases: SuggestedPhrase[]; adds: SuggestedAdd[]; loading?: boolean }

export const NO_SUGGESTIONS: Suggestions = { phrases: [], adds: [] }

/** A /suggest answer, keeping only well-formed parts. */
export function cleanSuggestions(data: any): Suggestions {
  const phrases = Array.isArray(data?.phrases) ? data.phrases
    .filter((p: any) => Number.isInteger(p?.from) && Number.isInteger(p?.to) && typeof p?.text === 'string')
    .map((p: any): SuggestedPhrase => {
      const kind = typeof p.kind === 'string' ? p.kind.trim() : ''
      const label = typeof p.label === 'string' ? p.label.trim() : ''
      return { from: p.from, to: p.to, text: p.text, kind,
        way: p.way === 'any' && kind ? 'any' : 'detail', mode: p.mode === 'one' ? 'one' : 'kind',
        label: label || p.text.trim().split(/\s+/).slice(-2).join(' ') }
    }) : []
  const adds = Array.isArray(data?.adds) ? data.adds
    .filter((a: any) => typeof a?.key === 'string' && typeof a?.text === 'string' && a.text.includes('<') && Number.isInteger(a?.at))
    .map((a: any): SuggestedAdd => ({ key: a.key, label: typeof a.label === 'string' && a.label.trim() ? a.label : a.key, at: a.at, text: a.text,
      ...(Number.isInteger(a?.order) ? { order: a.order } : {}),
      ...(typeof a?.then === 'string' && a.then.includes('<') ? { then: a.then } : {}),
      ...(Array.isArray(a?.unless) ? { unless: a.unless.filter((w: unknown) => typeof w === 'string') } : {}) })) : []
  return { phrases, adds }
}

/** A way's name, as every control says it. */
export const WAY_NAMES: Record<PhraseWay, string> = { detail: 'Add Detail', any: 'Add Variety' }

/** The prompt with an add written in, and where its slot's `<` lands. */
export function insertAdd(prompt: string, add: SuggestedAdd): { text: string; slotAt: number } {
  const at = Math.max(0, Math.min(prompt.length, add.at))
  return { text: prompt.slice(0, at) + add.text + prompt.slice(at), slotAt: at + add.text.indexOf('<') }
}

/** The other adds once `taken` is written in at `at` (its words `len` long), in the new text's
    offsets: one at the same place that goes before it stays there; one that goes after it moves
    past the words and takes its `then` words (", <camera>" once it no longer follows a comma). */
export function carryAdds<T extends SuggestedAdd>(adds: readonly T[], taken: SuggestedAdd, at: number, len: number): T[] {
  return adds.filter(a => a.key !== taken.key).map(a => {
    if (a.at < at) return a
    if (a.at > at) return { ...a, at: a.at + len }
    if ((a.order ?? 0) < (taken.order ?? 0)) return a
    return { ...a, at: a.at + len, text: a.then ?? a.text }
  })
}
