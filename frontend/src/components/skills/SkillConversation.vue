<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import axios from 'axios'
import { ArrowUpIcon, ChatBubbleLeftRightIcon, ChevronDownIcon, PlusIcon } from '@heroicons/vue/24/outline'
import AgentIcon from '../icons/AgentIcon.vue'
import Button from '../ui/Button.vue'
import IconButton from '../ui/IconButton.vue'
import ActionMenu from '../ActionMenu.vue'
import { getChatDraft } from '../../composables/useChatDraft'
import { dismissKeyboard } from '../../composables/useViewport'
import { reportActionError } from '../../composables/useToasts'
import { endpoint, type Skill, type Thread } from './workspace'

const props = defineProps<{ skill: Skill; version: string; focus: string; disabled: boolean }>()
const emit = defineEmits<{ busy: [boolean]; changed: [] }>()
const router = useRouter()
const threads = ref<Thread[]>([])
const current = ref<number>()
const recent = computed(() => threads.value.find(t => t.quick))
const log = ref<HTMLElement>()
const messages = ref<{ text: string; user: boolean }[]>([])
const opened = ref(false)
const text = ref('')
const working = ref(false)
const menu = ref<{ x: number; y: number }>()
const drafts = new Map<number | undefined, string>()
let serial = 0

async function refresh() {
  const ticket = ++serial
  const params = { key: props.skill.key }
  const chats = await axios.get(endpoint() + '/chats', { params })
  if (ticket !== serial) return
  threads.value = chats.data
  if (!current.value) return
  const result = await axios.get(endpoint() + '/messages', { params: { ...params, chat_id: current.value } })
  if (ticket !== serial) return
  messages.value = result.data
  await nextTick()
  if (log.value) log.value.scrollTop = log.value.scrollHeight
}
function sync() {
  refresh().catch(error => reportActionError("Couldn’t load skill chats.", error))
}
watch(() => props.skill.key, sync, { immediate: true })

function choose(thread?: Thread) {
  if (thread && !thread.quick) {
    router.push({ name: 'chat', params: { id: thread.id } })
    return
  }
  drafts.set(current.value, text.value)
  current.value = thread?.id
  text.value = drafts.get(current.value) || ''
  opened.value = !!thread
  messages.value = []
  sync()
}
async function send(promote = false) {
  if (working.value || props.disabled || (!promote && !text.value.trim())) return
  working.value = true
  emit('busy', true)
  try {
    const { data } = await axios.post(endpoint() + '/conversation', {
      key: props.skill.key, chat_id: current.value, version: props.version,
      focus: props.focus, promote, text: text.value,
    }, { timeout: 0 })
    if (promote) {
      getChatDraft(data.chat_id).text = text.value
      text.value = ''
      choose()
      emit('busy', false)
      await router.push({ name: 'chat', params: { id: data.chat_id } })
      return
    }
    drafts.delete(current.value)
    current.value = data.chat_id
    opened.value = true
    text.value = ''
    dismissKeyboard()
    emit('changed')
    await refresh()
  } catch (error) {
    if (axios.isAxiosError(error) && error.response?.data?.chat_id) {
      drafts.delete(current.value)
      current.value = error.response.data.chat_id
      opened.value = true
    }
    if (axios.isAxiosError(error) && error.response?.status === 409) emit('changed')
    reportActionError("Couldn’t complete the skill request.", error)
    sync()
  } finally {
    emit('busy', false)
    working.value = false
  }
}
</script>

<template>
  <section class="min-h-0 shrink-0 py-3">
    <div class="flex flex-wrap items-center gap-1 text-xs">
      <AgentIcon class="mr-1 h-icon-nav w-icon-nav shrink-0 text-accent" />
      <button class="flex min-w-0 max-w-[42%] items-center gap-1 rounded px-1 py-1 hover:bg-overlay-subtle" :disabled="working"
        @click.stop="menu = { x: $event.clientX, y: $event.clientY }">
        <span class="truncate">{{ threads.find(t => t.id === current)?.name || 'Skill chats' }}</span>
        <ChevronDownIcon class="h-icon-inline w-icon-inline shrink-0" />
      </button>
      <span class="ml-auto" />
      <Button v-if="!current && recent" size="sm" variant="ghost" :title="recent.name" @click="choose(recent)">Resume</Button>
      <IconButton v-if="current" title="New conversation" aria-label="New conversation" :disabled="working" @click="choose()">
        <PlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
      <Button v-if="current" size="sm" variant="ghost" @click="opened = !opened">{{ opened ? 'Hide' : 'Show' }}</Button>
      <Button size="sm" variant="ghost" :disabled="disabled || working" @click="send(true)">
        <ChatBubbleLeftRightIcon class="h-icon-inline w-icon-inline" />{{ current ? 'Continue in Chats' : 'New chat' }}
      </Button>
    </div>
    <ActionMenu v-if="menu" :position="menu" :actions="[
      { id: 'fresh', label: 'New conversation', action: () => choose() },
      ...threads.map(t => ({ id: t.id, label: (t.origin ? 'Created in · ' : t.quick ? 'Quick edit · ' : 'Chat · ') + t.name, action: () => choose(t) })),
    ]" @close="menu = undefined" />
    <div v-if="opened" ref="log" class="flex max-h-[24dvh] flex-col gap-2 overflow-auto py-2 text-sm">
      <div v-for="(m, i) in messages" :key="i" class="shrink-0 whitespace-pre-wrap break-words select-text"
        :class="m.user ? 'max-w-[88%] self-end rounded-xl bg-surface-raised px-3 py-2' : 'text-content-secondary'">{{ m.text }}</div>
    </div>
    <form class="mt-1 flex items-end gap-2 rounded-xl bg-field p-3 focus-within:ring-1 focus-within:ring-accent" @submit.prevent="send()">
      <label class="min-w-0 flex-1">
        <span class="block truncate font-mono text-xs text-content-muted">{{ focus }}</span>
        <textarea v-model="text" class="mt-1 block w-full resize-none bg-transparent text-sm outline-none" rows="2"
          :placeholder="disabled && !working ? 'Save or cancel your draft first' : 'Ask about or edit this skill…'"
          :disabled="working" @keydown.enter.exact.prevent="!$event.isComposing && send()" />
      </label>
      <Button size="sm" :loading="working" :disabled="disabled || !text.trim()" aria-label="Send" @click="send()"><ArrowUpIcon class="h-icon-nav w-icon-nav"/></Button>
    </form>
  </section>
</template>
