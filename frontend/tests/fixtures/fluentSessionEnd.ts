import { computed, createApp, defineComponent, ref } from 'vue'
import { getCurrentProfileId, setCurrentProfileId } from '../../src/composables/useProfile'
import { usePromptProgram } from '../../src/composables/usePromptProgram'
import { usePromptSuggestions } from '../../src/composables/usePromptSuggestions'
import { useToasts } from '../../src/composables/useToasts'
import { useToolElements } from '../../src/composables/useToolElements'

declare global {
  interface Window {
    fluentSessionTest?: {
      prompt: ReturnType<typeof ref<string>>
      globalPrefs: ReturnType<typeof ref<Record<string, any>>>
      program: ReturnType<typeof usePromptProgram>
      toasts: ReturnType<typeof useToasts>['toasts']
      elements: ReturnType<typeof useToolElements>
      suggestions: ReturnType<typeof usePromptSuggestions>
      setCurrentProfileId: typeof setCurrentProfileId
      getCurrentProfileId: typeof getCurrentProfileId
    }
  }
}

const App = defineComponent({
  setup() {
    const ownerProfileId = getCurrentProfileId()
    const prompt = ref('a <cat> in the rain')
    const promptOptions = ref<Record<string, any>>({ programChoices: {} })
    const globalPrefs = ref<Record<string, any>>({
      prompt: 'a <cat> in the rain',
      inputImages: [],
      promptOptions: { autoImprove: { enabled: false } },
      elements: {
        attached: [{ asset_id: 42, revision_id: 1, name: 'Milo', kind: 'character' }],
        images: [],
        loras: [],
      },
    })
    const toolLoras = ref<any[]>([])
    const program = usePromptProgram({
      prompt,
      toolId: ref('flux'),
      projectId: ref(1),
      enabled: computed(() => true),
      promptOptions,
      setPromptOptions: (next) => { promptOptions.value = next },
      scopeKey: () => 'tab-closed-r12',
      profileId: () => ownerProfileId,
      prepareWhenFound: () => true,
    })
    const elements = useToolElements({
      toolId: () => 'flux',
      taskType: () => 'text_to_image',
      projectId: () => 1,
      globalPrefs,
      toolLoras,
      parameters: () => ({}),
      maxRefs: () => 4,
      refsAllowed: () => true,
      scopeKey: () => 'tab-closed-r12',
      debounceMs: 60,
    })
    const suggestions = usePromptSuggestions({
      prompt,
      active: () => !program.sessionSuspended.value,
      session: () => program.sessionGeneration.value,
      context: () => ({ project_id: 1, scope_key: 'tab-closed-r12' }),
    })
    window.fluentSessionTest = {
      prompt,
      globalPrefs,
      program,
      elements,
      toasts: useToasts().toasts,
      suggestions,
      setCurrentProfileId,
      getCurrentProfileId,
    }
    return () => null
  },
})

createApp(App).mount('#app')
