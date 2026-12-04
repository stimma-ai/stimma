import { createApp, h, reactive } from 'vue'
import AgentSection from '../../src/components/settings/sections/AgentSection.vue'
import AccountSection from '../../src/components/settings/sections/AccountSection.vue'
import { initAuth } from '../../src/composables/useAuth'
import '../../src/style.css'

const state = reactive({ section: '', navigated: [] as string[] })
;(window as any).modelSlotsTest = state
;(window as any).modelSlotsTest.start = async (section: string) => {
  await initAuth()
  state.section = section
}
createApp({
  render: () => state.section === 'agent'
    ? h(AgentSection)
    : state.section === 'account'
      ? h(AccountSection, { onNavigate: (to: string) => state.navigated.push(to) })
      : null,
}).mount('#app')
