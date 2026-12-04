import { createApp, h, reactive } from 'vue'
import AIConnectionsSection from '../../src/components/settings/connections/AIConnectionsSection.vue'
import '../../src/style.css'

const state = reactive({ wizard: false, mounted: false })
;(window as any).connectionsTest = state
createApp({ render: () => (state.mounted ? h(AIConnectionsSection, { wizard: state.wizard }) : null) }).mount('#app')
