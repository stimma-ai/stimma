import { createApp, h, ref } from 'vue'
import '../../src/style.css'
import V2PermissionPrompt from '../../src/components/hitl/V2PermissionPrompt.vue'

// Put the card below the fold, with the same estimated height as the transcript.
;(window as any).mountCard = (args: Record<string, any>, prompt = 'Approve this step') => {
  const response = ref<{ approved: boolean; scope?: string } | null>(null)
  createApp({
    render: () => h('div', { style: 'height: 360px; overflow-y: auto' }, [
      h('div', { style: 'height: 800px' }),
      h('div', { 'data-card': '', style: 'content-visibility: auto; contain-intrinsic-size: auto 80px' }, [
        h(V2PermissionPrompt, {
          completed: !!response.value, response: response.value,
          onRespond: value => { response.value = value; (window as any).lastResponse = value },
          action: { type: 'v2_tool_permission', prompt, node_id: 'call-1', tool_call_id: 'call-1', v2_tool_args: args },
        }),
      ]),
    ]),
  }).mount('#app')
}
