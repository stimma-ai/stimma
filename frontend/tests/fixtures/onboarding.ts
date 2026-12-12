import { createApp, h } from 'vue'
import { routeLocationKey } from 'vue-router'
import ProviderManagerButton from '../../src/components/ProviderManagerButton.vue'
import ReadinessPanel from '../../src/components/ReadinessPanel.vue'
import FoldersCoachmark from '../../src/components/FoldersCoachmark.vue'
import { useReadiness } from '../../src/composables/useReadiness'
import { useDirectoryPickerHost } from '../../src/composables/useDirectoryPicker'
import '../../src/style.css'

// Setup as the app shows it, with the Assets link the coach mark points at.
// The in-app folder picker stands in for the system one.
const picker = useDirectoryPickerHost()
;(window as any).onboardingTest = {
  start: () => useReadiness().refreshReadiness(),
  pickerOpen: () => Boolean(picker.request.value),
  pick: (path: string | null) => picker.resolve(path),
}
createApp({
  render: () => [
    h('button', { 'data-tour': 'assets', class: 'fixed left-2 top-32 w-48 px-3 py-1.5 text-sm' }, 'Assets'),
    location.search === '?manager' && h(ProviderManagerButton),
    h(ReadinessPanel),
    h(FoldersCoachmark),
  ],
}).provide(routeLocationKey, { name: 'home' } as any).mount('#app')
