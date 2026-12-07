import { computed, createApp, h, ref, watch } from 'vue'
import axios from 'axios'
import '../../src/style.css'
import { devModeRef } from '../../src/appConfig'
import FluentControl from '../../src/components/generation/FluentControl.vue'
import ToolLlmDebugPanel from '../../src/components/generation/ToolLlmDebugPanel.vue'
import { usePromptProgram, type EnhanceLevel } from '../../src/composables/usePromptProgram'
import { setCurrentProfileId } from '../../src/composables/useProfile'
import type { LlmDebugTab } from '../../src/utils/llmDebugTrace'

// Mirror src/api.js's profile header interceptor so X-Profile-ID is verified end-to-end.
axios.interceptors.request.use((config: any) => {
  const pid = config.profileId !== undefined ? config.profileId : undefined
  if (pid) {
    config.headers = config.headers || {}
    config.headers['X-Profile-ID'] = pid
  }
  return config
})

const ownerProfile = 'profile-alpha'
setCurrentProfileId(ownerProfile)
devModeRef.value = false

const level = ref<EnhanceLevel>('fill')
const way = ref<'fluent' | 'direct' | 'raw'>('fluent')
const prompt = ref('A <young potter> working in a warm studio')
const promptOptions = ref<any>({})
const llmDebugOpen = ref(false)
const llmDebugTab = ref<LlmDebugTab>('fluent')

watch(devModeRef, (on) => {
  if (!on) llmDebugOpen.value = false
})

const program = usePromptProgram({
  toolId: ref('flux-dev'),
  prompt,
  enabled: computed(() => way.value === 'fluent'),
  projectId: ref(1),
  promptOptions,
  setPromptOptions: (next: any) => { promptOptions.value = next },
  prepareWhenFound: () => false,
  scopeKey: () => 'tool-tab-42',
  profileId: () => ownerProfile,
})

;(window as any).setDevMode = (on: boolean) => { devModeRef.value = on }
;(window as any).setWay = (w: 'fluent' | 'direct' | 'raw') => { way.value = w }

createApp({
  render: () => h('div', { class: 'p-4 space-y-3' }, [
    devModeRef.value
      ? h('button', {
          type: 'button',
          'data-tool-llm-debug-trigger': '',
          onClick: () => { llmDebugOpen.value = true },
        }, 'LLM Debug')
      : null,
    h(FluentControl, {
      program,
      raw: way.value === 'raw',
      direct: way.value === 'direct',
      enhance: level.value,
      llmUnconfigured: false,
      modelName: 'Flux Dev',
      onMode: (v: EnhanceLevel) => { level.value = v },
      onWay: (v: 'fluent' | 'direct' | 'raw') => { way.value = v },
    }),
    h(ToolLlmDebugPanel, {
      show: llmDebugOpen.value,
      initialTab: llmDebugTab.value,
      program,
      scopeKey: 'tool-tab-42',
      profileId: ownerProfile,
      'onUpdate:tab': (tab: LlmDebugTab) => { llmDebugTab.value = tab },
      onClose: () => { llmDebugOpen.value = false },
    }),
  ]),
}).mount('#app')
