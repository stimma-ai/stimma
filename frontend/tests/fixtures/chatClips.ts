import { createApp, h, provide, ref } from 'vue'
import AskUserPrompt from '../../src/components/hitl/AskUserPrompt.vue'
import ChatInputAttachments from '../../src/components/chat/ChatInputAttachments.vue'
import MediaDisplay from '../../src/components/chat/MediaDisplay.vue'
import { CHAT_MEDIA_COLLECTIONS, useChatMediaCollections } from '../../src/composables/useChatMediaCollections'
import '../../src/style.css'

// ?ids=1,2 are the question's options; ?show=1,2 are the results shown above it.
const params = new URLSearchParams(location.search)
const idsOf = (key: string) => (params.get(key) || '').split(',').filter(Boolean).map(Number)
const label = (id: number) => `${params.get('prefix') || 'Option'} ${id}`
const events = { answers: [] as string[], opened: [] as number[] }
Object.assign(window, { clips: events })

createApp({
  setup() {
    const attachments = ref(idsOf('attach').map(media_id => ({ media_id })))
    const response = ref<{ answer: string } | null>(null)
    provide(CHAT_MEDIA_COLLECTIONS, useChatMediaCollections({ attachments: ref([]), canAttach: () => true, compare: () => {},
      panelAvailable: false, panelItemId: ref(null), openPanel: () => {}, closePanel: () => {} }))
    const rows = idsOf('show').map(id => ({ id, input: { type: 'output_only' }, output: { status: 'complete', media_id: id, asset_id: id, file_format: 'wav' } }))
    const options = idsOf('ids').map(id => ({ label: label(id), description: `Take ${id}`, media_id: id }))
    return () => h('div', { style: 'width: 700px; max-width: 100%' }, [
      rows.length ? h(MediaDisplay, { displayData: { title: 'Voices', status: 'complete', rows }, chatItemId: 1, onViewImage: (id: number) => events.opened.push(id) }) : null,
      attachments.value.length ? h(ChatInputAttachments, { attachments: attachments.value, onRemove: (i: number) => { attachments.value.splice(i, 1) } }) : null,
      options.length ? h(AskUserPrompt, {
        action: { type: 'ask_user', prompt: 'Which one?', node_id: 'q', ...(params.has('grouped') ? { ask_questions: [{ title: 'First', question: 'Voice: which?', options: options.slice(0, 2) }, { title: 'Second', question: 'And then?', options: options.slice(2) }] } : { ask_options: options }) },
        completed: !!response.value, response: response.value,
        onRespond: (value: { answer: string }) => { events.answers.push(value.answer); response.value = value },
        'onView-image': (id: number) => events.opened.push(id),
      }) : null,
    ])
  },
}).mount('#app')
