// What the chat's split view needs to show a video as its timeline: whether
// the viewed version is one, and a handle on the editor for the Space key.
import { computed, ref } from 'vue'
import { productionsEnabled } from './useExperimentalProductions'
import { isProductionRevision } from './detect'

export function useProductionHero(revision: () => { sidecars?: Array<Record<string, any>> } | null | undefined) {
  const production = computed(() => productionsEnabled.value && isProductionRevision(revision()))
  const productionRef = ref<{ togglePlayback: () => void } | null>(null)
  return { production, productionRef }
}
