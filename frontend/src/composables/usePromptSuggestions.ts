/**
 * Suggest, the prompt editor's recommendations in Fluent.
 *
 * It asks, for the prompt as it stands, which written phrases are worth changing (`phrases`:
 * Add Detail or Add Variety, with their kind and label) and which slots it could add (`adds`: a face, the camera,
 * the light, the setting, the time of day; at most three).
 * It runs a moment after typing stops and when the box loses focus, remembers each answer by
 * the exact prompt text, and drops answers that come back for text that has since changed.
 * The answer's shapes and checks are in utils/promptSuggestions.ts. A failure changes nothing.
 */
import axios from 'axios'
import { getApiBase } from '../apiConfig'
import { getCurrentProfileId, useProfile } from './useProfile'
import { createPromptSuggestions, type PromptSuggestionsOptions } from './promptSuggestionsCore'

export type { PromptSuggestionsOptions } from './promptSuggestionsCore'
export type { PhraseWay, SuggestedAdd, SuggestedPhrase, Suggestions } from '../utils/promptSuggestions'
export { carryAdds, insertAdd, WAY_NAMES, NO_SUGGESTIONS } from '../utils/promptSuggestions'

export function usePromptSuggestions(o: PromptSuggestionsOptions) {
  const { currentProfileId } = useProfile()
  return createPromptSuggestions(o, {
    currentProfileId,
    initialProfileId: getCurrentProfileId() ?? null,
    post: (path, payload, config) => axios.post(`${getApiBase()}${path}`, payload, config as any),
  })
}
