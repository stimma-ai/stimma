import { createApp, h } from 'vue'
import '../../src/style.css'
import V2PermissionPrompt from '../../src/components/hitl/V2PermissionPrompt.vue'

// The permission card for one call, as the chat shows it: window.mountCard(args)
// mounts a card whose v2_tool_args are `args`.
;(window as any).mountCard = (args: Record<string, any>, prompt = 'Approve this step') => {
  createApp({ render: () => h('div', { 'data-card': '' }, [h(V2PermissionPrompt, {
    action: { type: 'v2_tool_permission', prompt, node_id: 'call-1', tool_call_id: 'call-1', v2_tool_args: args },
  })]) }).mount('#app')
}
