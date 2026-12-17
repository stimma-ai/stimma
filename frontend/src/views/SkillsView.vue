<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import axios from 'axios'
import { ArrowUturnLeftIcon, ArrowUturnRightIcon, BookOpenIcon, ChevronLeftIcon, FolderOpenIcon, PlayIcon, PlusIcon, TrashIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import PageHeader from '../components/ui/PageHeader.vue'
import SearchField from '../components/ui/SearchField.vue'
import SegmentedControl from '../components/ui/SegmentedControl.vue'
import Toggle from '../components/ui/Toggle.vue'
import ReadOnlyCode from '../components/viewers/ReadOnlyCode.vue'
import AppImage from '../components/media/AppImage.vue'
import SkillConversation from '../components/skills/SkillConversation.vue'
import SkillFiles from '../components/skills/SkillFiles.vue'
import { endpoint, root, type Skill, type Change, type Tree, base64, getFile, imageType } from '../components/skills/workspace'
import { addToast, reportActionError } from '../composables/useToasts'
import { getApiBase } from '../apiConfig'
import { marked } from 'marked'
import DOMPurify from 'dompurify'

const route = useRoute()
const dateFormat = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' })
const day = (seconds: number) => dateFormat.format(new Date(seconds * 1000))
const router = useRouter()
const skills = ref<Skill[]>([])
const skill = computed(() => skills.value.find(s => s.key === route.query.skill))
const query = ref('')
const filter = ref('All')
const groups = computed(() => {
  const grouped = new Map<string, Skill[]>()
  for (const s of [...skills.value].sort((a,b) => Number(b.personal) - Number(a.personal) || a.name.localeCompare(b.name))) {
    if (filter.value !== 'All' && s.personal !== (filter.value === 'Personal')) continue
    if (![s.name, s.description, s.pack].join(' ').toLowerCase().includes(query.value.trim().toLowerCase())) continue
    const group = s.personal ? 'Personal' : s.pack
    if (!grouped.has(group)) grouped.set(group, [])
    grouped.get(group)!.push(s)
  }
  return [...grouped.entries()]
})
const tree = ref<Tree>()
const file = ref(root)
const source = ref<string | null>(null)
const draft = ref('')
const editing = ref(false)
const working = ref(false)
const sending = ref(false)
const locked = computed(() => working.value || sending.value)
const errorText = ref('')
const drawer = ref(false)
const image = ref('')
const markdown = computed(() => {
  let text = (source.value || '').replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '').replace(/^\s+/, '')
  const heading = text.match(/^# (.+)(?:\r?\n|$)/)
  if (file.value === root && heading?.[1].trim().toLowerCase() === skill.value?.name.trim().toLowerCase()) text = text.slice(heading[0].length)
  return DOMPurify.sanitize(marked.parse(text, { async: false }), {
    ALLOWED_TAGS: ['p','h1','h2','h3','h4','pre','code','strong','em','ul','ol','li','blockquote','br','table','thead','tr','th','tbody','td','hr'],
    ALLOWED_ATTR: [],
  })
})
let sequence = 0
function clearFile() {
  if (image.value) URL.revokeObjectURL(image.value)
  image.value = ''
  source.value = null
  editing.value = false
  draft.value = ''
}
onBeforeUnmount(() => { sequence++; clearFile() })
function canLeave() {
  if (editing.value && draft.value !== source.value) {
    addToast('Save or cancel the file edit first.', 'info')
    return false
  }
  return !working.value && !sending.value
}
onBeforeRouteLeave(canLeave)
onBeforeRouteUpdate(canLeave)
function failure(error: unknown) {
  const detail = axios.isAxiosError(error) && error.response?.data?.detail
  errorText.value = typeof detail === 'string' ? detail : 'Couldn’t load or update the skill.'
  reportActionError(errorText.value, error)
}
async function loadFile(path: string, ticket: number) {
  const selected = skill.value!
  const bytes = await getFile(selected.key, tree.value!.version, path)
  if (ticket !== sequence) return
  clearFile()
  file.value = path
  drawer.value = false
  const type = imageType(path)
  if (type) image.value = URL.createObjectURL(new Blob([bytes], { type }))
  if (!bytes.includes(0)) {
    try {
      source.value = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
      draft.value = source.value
    } catch { /* Binary preview */ }
  }
}
async function refresh(path = file.value) {
  const ticket = ++sequence
  working.value = true
  errorText.value = ''
  try {
    const { data } = await axios.get<Skill[]>(endpoint())
    if (ticket !== sequence) return
    skills.value = data
    if (route.query.folder) {
      const found = data.find(s => s.files_path === route.query.folder)
      if (found) {
        working.value = false
        await router.replace({ name: 'skills', query: { skill: found.key } })
        return
      }
    }
    if (!skill.value) return
    const result = await axios.get<Tree>(endpoint() + '/tree', { params: { key: skill.value.key } })
    if (ticket !== sequence) return
    tree.value = result.data
    await loadFile(result.data.files.some(f => !f.folder && f.path === path) ? path : root, ticket)
  } catch (error) { if (ticket === sequence) failure(error) }
  finally { if (ticket === sequence) working.value = false }
}
watch(() => route.fullPath, () => {
  if (route.name !== 'skills') return
  tree.value = undefined
  clearFile()
  drawer.value = false
  refresh(root)
}, { immediate: true })
onActivated(() => { if (!editing.value && !locked.value && route.name === 'skills') refresh() })

function navigate(key?: string) {
  router.push({ name: 'skills', query: key ? { skill: key } : {} })
}
async function run(fn: () => Promise<void>) {
  if (locked.value) return
  working.value = true
  errorText.value = ''
  try { await fn() } catch (error) { failure(error) }
  finally { working.value = false }
}
function open(path: string) {
  if (!canLeave()) return
  run(() => loadFile(path, ++sequence))
}
function catalogChanged() {
  window.dispatchEvent(new CustomEvent('stimpacks-changed'))
}
function create(from?: string) {
  run(async () => {
    const { data } = await axios.post(endpoint(), { source: from })
    working.value = false
    catalogChanged()
    navigate(data.key)
  })
}
function edit(changes: Change[], next = file.value, action = 'edit', key = skill.value!.key) {
  run(async () => {
    const { data } = await axios.post(endpoint() + '/edit', { key, version: tree.value?.version || '', changes, action })
    catalogChanged()
    if (action === 'delete') {
      const name = skills.value.find(s => s.key === key)?.name || 'skill'
      const original = landing
      landing = undefined
      working.value = false
      let undone = false
      let enabling: Promise<unknown> = Promise.resolve()
      if (data?.restore) addToast(`Deleted ${name}`, 'info', 8000, { label: 'Undo', onClick: () => { undone = true; enabling.finally(() => restore(data.restore)) } })
      if (original && skills.value.find(s => s.key === original)?.enabled === false) {
        enabling = axios.post(endpoint() + '/edit', { key: original, version: '', changes: [], action: 'enable' })
        await enabling
      }
      if (!undone) navigate(original)
    } else if (action === 'keep') {
      await refresh()
    } else {
      editing.value = false
      await refresh(next)
      if (changes.length === 1 && changes[0].op === 'add' && changes[0].content === '') editing.value = true
    }
  })
}
// A copy's original: the recorded source, or by name for copies made before sources were recorded.
function originalOf(item: Skill) {
  return skills.value.find(s => s.key === (item.original ?? item.other))
}
async function restore(token: string) {
  try {
    const { data } = await axios.post(endpoint() + '/restore', { restore: token })
    catalogChanged()
    navigate(data.key)
  } catch (error) { failure(error) }
}
let landing: string | undefined
function remove(next?: string | null) {
  landing = next || undefined
  edit([], root, 'delete')
}
function toggle(item: Skill) {
  edit([], file.value, item.enabled ? 'disable' : 'enable', item.key)
}
function save() {
  edit([{ op: 'write', path: file.value, content: base64(new TextEncoder().encode(draft.value)) }])
}
function testSkill() {
  run(async () => {
    const url = getApiBase() + '/chats'
    const { data } = await axios.post(url, { name: 'Test ' + skill.value!.name })
    await axios.post(`${url}/${data.id}/invoke-skill`, { name: skill.value!.key })
    working.value = false
    router.push({ name: 'chat', params: { id: data.id } })
  })
}
</script>

<template>
  <div class="flex h-full flex-col bg-base text-content">
    <PageHeader :rule="false">
      <template #title>
        <span v-if="!skill" class="compact:hidden">Skills</span>
        <span v-else class="flex items-center gap-2">
          <button class="flex items-center gap-1 font-sans text-ctl font-normal text-content-secondary hover:text-content" @click="navigate()">
            <ChevronLeftIcon class="size-4" />Skills
          </button>
          <span class="truncate">{{ skill.name }}</span>
        </span>
      </template>
      <template #actions>
        <Button v-if="!skill" size="sm" :disabled="locked" @click="create()"><PlusIcon class="size-4"/>New skill</Button>
        <template v-else>
          <Button v-if="skill.testable && skill.enabled" size="sm" variant="secondary" :disabled="locked || editing" @click="testSkill()">
            <PlayIcon class="size-4"/>Test<span class="hidden sm:inline"> skill</span>
          </Button>
          <IconButton v-if="skill.personal" title="Delete skill" aria-label="Delete skill" :disabled="locked || editing || !tree" @click="remove()"><TrashIcon class="h-icon-nav w-icon-nav"/></IconButton>
        </template>
      </template>
    </PageHeader>
    <div v-if="errorText" class="flex items-center gap-3 px-page py-2 text-ctl text-red-400">
      {{ errorText }}<Button variant="secondary" size="sm" @click="refresh()">Reload</Button>
    </div>
    <div v-if="!skill" class="flex-1 overflow-auto">
      <div class="mx-auto max-w-4xl p-page">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <SegmentedControl v-model="filter" aria-label="Source" :options="['All','Personal','Stimpacks'].map(value => ({ value, label: value }))" />
          <SearchField v-model="query" class="sm:w-56" placeholder="Search skills" clearable/>
        </div>
        <section v-for="([group, items], index) in groups" :key="group" class="mt-7">
          <div class="mb-2 flex items-center justify-between">
            <h2 class="font-brand text-lg font-semibold">{{ group }}</h2>
            <span v-if="!index" class="text-xs text-content-tertiary">Enabled</span>
          </div>
          <div class="divide-y divide-edge-subtle">
            <div v-for="item in items" :key="item.key" class="flex items-center gap-3 py-3">
              <button class="group flex min-w-0 flex-1 items-center gap-3 text-left" @click="navigate(item.key)">
                <span class="rounded-md bg-surface-raised p-2.5 text-content-secondary"><BookOpenIcon class="size-5"/></span>
                <span class="min-w-0">
                  <span class="text-sm font-medium group-hover:text-accent">{{ item.name }}</span>
                  <span v-if="item.other" class="ml-2 text-xs text-selection">{{ item.personal ? (item.original_updated ? 'Original updated' : (originalOf(item) ? 'Copied from ' + originalOf(item)!.pack : 'Personal copy')) : skills.find(s => s.key === item.other)?.enabled ? 'Using personal copy' : 'Personal copy available' }}</span>
                  <span class="mt-0.5 line-clamp-2 text-ctl text-content-secondary">{{ item.description }}</span>
                  <span v-if="item.personal && item.edited" class="mt-0.5 block text-xs text-content-tertiary">Edited {{ day(item.edited) }}</span>
                </span>
              </button>
              <Toggle :label="'Enable ' + item.name" :model-value="item.enabled" :disabled="locked" @update:model-value="toggle(item)"/>
            </div>
          </div>
        </section>
        <p v-if="!groups.length && !working" class="mt-8 text-sm text-content-secondary">{{ query ? 'No matching skills' : 'Create a skill here or ask in a chat.' }}</p>
      </div>
    </div>
    <div v-else-if="tree" class="flex min-h-0 flex-1">
      <aside class="w-full shrink-0 flex-col bg-surface p-3 sm:flex sm:w-52 lg:w-60" :class="drawer ? 'flex' : 'hidden'">
        <Button v-if="drawer" size="sm" variant="ghost" class="sm:hidden" @click="drawer = false">Back to file</Button>
        <SkillFiles :entries="tree.files" :file="file" :personal="skill.personal" :disabled="locked || editing" @open="open" @edit="edit"/>
        <div class="mt-4 space-y-3 px-2 text-xs text-content-tertiary">
          <div class="flex items-center justify-between text-ctl text-content">Enabled
            <Toggle :model-value="skill.enabled" :disabled="locked || editing" label="Enable skill" @update:model-value="toggle(skill)" />
          </div>
          <div>{{ skill.personal ? 'Personal · This profile' : skill.pack }}</div>
          <button v-if="skill.personal ? originalOf(skill) : skill.other" class="text-left text-accent hover:underline" @click="navigate(skill.personal ? originalOf(skill)!.key : skill.other!)">{{ skill.personal ? 'View original' : 'Open personal copy' }}</button>
          <div>Edited {{ day(tree.edited) }}</div>
        </div>
      </aside>
      <section class="mx-auto min-w-0 max-w-4xl flex-1 flex-col px-page sm:flex" :class="drawer ? 'hidden' : 'flex'">
        <div class="flex h-header shrink-0 items-center gap-1">
          <IconButton class="sm:hidden" aria-label="Files" @click="drawer = true"><FolderOpenIcon class="size-5"/></IconButton>
          <span class="mr-auto truncate font-mono text-xs text-content-tertiary">{{ file }}</span>
          <template v-if="editing">
            <Button size="sm" variant="ghost" @click="editing = false; draft = source || ''">Cancel</Button>
            <Button size="sm" :disabled="locked" @click="save">Save</Button>
          </template>
          <template v-else-if="skill.personal">
            <IconButton :disabled="locked || !tree.undo" title="Undo" aria-label="Undo" @click="edit([],file,'undo')"><ArrowUturnLeftIcon class="size-4"/></IconButton>
            <IconButton :disabled="locked || !tree.redo" title="Redo" aria-label="Redo" @click="edit([],file,'redo')"><ArrowUturnRightIcon class="size-4"/></IconButton>
            <SegmentedControl v-if="source !== null" model-value="preview" :options="[{value:'preview', label:'Preview'}, {value:'edit', label:'Edit', disabled:locked}]" @update:model-value="editing = $event === 'edit'"/>
          </template>
        </div>
        <div v-if="skill.personal && skill.original_updated && skill.original" class="mb-4 flex flex-wrap items-center gap-3 rounded-lg bg-surface p-3 text-ctl text-content-secondary">
          <span class="min-w-32 flex-1">{{ skills.find(s => s.key === skill!.original)?.pack }} updated the original since you copied it.</span>
          <Button size="sm" variant="secondary" @click="navigate(skill.original!)">View original</Button>
          <Button size="sm" variant="secondary" :disabled="locked || editing" @click="remove(skill.original)">Use original</Button>
          <Button size="sm" variant="ghost" :disabled="locked || editing" @click="edit([], file, 'keep')">Keep mine</Button>
        </div>
        <div v-if="!skill.personal" class="mb-4 flex flex-wrap items-center gap-3 rounded-lg bg-surface p-3 text-ctl text-content-secondary">
          <span class="min-w-32 flex-1">{{ skill.other ? skill.pack : 'Copying enables your copy and disables this version.' }}</span>
          <Button v-if="skill.other" size="sm" variant="secondary" @click="navigate(skill.other)">Open personal copy</Button>
          <Button v-else size="sm" :disabled="locked" @click="create(skill.key)">Copy to Personal</Button>
        </div>
        <div class="min-h-0 flex-1 overflow-auto">
          <AppImage v-if="image && !editing" :src="image" :alt="file" contain class="h-full w-full rounded-media" background-class="bg-matte" />
          <template v-else-if="!editing && file.endsWith('.md')">
            <div v-if="file === root" class="mb-6">
              <h2 class="font-brand text-2xl font-semibold">{{ skill.name }}</h2>
              <p class="mt-1 text-sm text-content-secondary">{{ skill.description }}</p>
            </div>
            <div class="select-text break-words text-[15px] leading-relaxed text-content-secondary [&_h1]:text-xl [&_h2]:text-lg [&_h3]:font-medium [&_h2]:text-content [&_h2]:font-semibold [&_p]:my-3 [&_ol]:list-decimal [&_ul]:list-disc [&_li]:ml-5 [&_pre]:overflow-auto [&_pre]:bg-surface [&_pre]:p-3 [&_code]:text-ctl" v-html="markdown"/>
          </template>
          <ReadOnlyCode v-else-if="source !== null" :key="file + editing" :text="source" :name="file" :editable="editing" :wrap="file.endsWith('.md')" @change="draft = $event"/>
          <p v-else class="text-sm text-content-muted">No preview available</p>
        </div>
        <SkillConversation v-if="skill.personal" :key="skill.key" :skill="skill" :version="tree.version" :focus="file" :disabled="working || editing" @busy="sending = $event" @changed="catalogChanged(); refresh()"/>
      </section>
    </div>
  </div>
</template>
