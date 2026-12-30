// A setting that is only shown for what uses it stays while that is selected:
// it does not go from under the pointer the moment it is turned off.
import { computed, ref, watch } from 'vue'

export function stillShown(of: () => string | null | undefined, used: () => boolean) {
  const last = ref<string | null | undefined>(null)
  watch(() => [of(), used()] as const, ([id, on]) => { if (on) last.value = id; else if (id !== last.value) last.value = null }, { immediate: true, flush: 'sync' })
  return computed(() => used() || (last.value != null && last.value === of()))
}
