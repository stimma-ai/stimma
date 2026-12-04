import { createApp, h, reactive } from 'vue'
import ToolProvidersSection from '../../src/components/settings/sections/ToolProvidersSection.vue'
import '../../src/style.css'

// The section as a surface uses it: creates land in the provider list.
const state = reactive({ providers: [] as any[], creates: [] as any[], wizard: new URLSearchParams(location.search).has('wizard') })
;(window as any).toolTest = state
createApp({ render: () => h(ToolProvidersSection, {
  providers: state.providers,
  wizard: state.wizard,
  onCreate: (config: any) => {
    state.creates.push(config)
    state.providers.push({ ...config, enabled: true, status: 'connected', tool_count: 3 })
  },
}) }).mount('#app')
