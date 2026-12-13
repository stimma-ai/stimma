<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronDownIcon, ChevronRightIcon, CodeBracketIcon, DocumentTextIcon, FolderIcon, FolderOpenIcon, PhotoIcon, PlusIcon } from '@heroicons/vue/24/outline'
import ActionMenu from '../ActionMenu.vue'
import Button from '../ui/Button.vue'
import IconButton from '../ui/IconButton.vue'
import OverflowButton from '../ui/OverflowButton.vue'
import Modal from '../ui/Modal.vue'
import MediaPickerPopover from '../generation/MediaPickerPopover.vue'
import { useMediaApi } from '../../composables/useMediaApi'
import { reportActionError } from '../../composables/useToasts'
import { base64, imageType, join, leaf, parent, root, treeRows, type Change, type Entry } from './workspace'

const props = defineProps<{ entries: Entry[]; file: string; personal: boolean; disabled: boolean }>()
const emit = defineEmits<{ open: [path: string]; edit: [changes: Change[], next: string] }>()
const folded = ref(new Set<string>())
const rows = computed(() => treeRows(props.entries, folded.value))
const menu = ref<{ x: number; y: number }>()
const subject = ref<Entry>()
const folder = ref('')
const replace = ref('')
const modal = ref('')
const name = ref('')
const input = ref<HTMLInputElement>()
const directory = ref<HTMLInputElement>()
const anchor = ref<HTMLElement>()
const picker = ref<'image'|'video'|'audio'>()
const { getMediaFileUrl, getMediaItem } = useMediaApi()
const trash = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7"/></svg>'

function show(event: MouseEvent, entry?: Entry) {
  event.stopPropagation()
  if (props.disabled || !props.personal) return
  subject.value = entry
  folder.value = entry ? entry.folder ? entry.path : parent(entry.path) : ''
  replace.value = ''
  menu.value = { x: event.clientX, y: event.clientY }
}
const actions = computed(() => {
  const entry = subject.value
  const add = [
    { id: 'asset', label: 'From Assets…' },
    { id: 'upload', label: 'From device…' },
    { id: 'paste', label: 'Paste…' },
  ]
  return [
    ...(!entry || entry.folder ? [...add, { id: 'import', label: 'Import folder…' },
      { id: 'file', label: 'New file' }, { id: 'folder', label: 'New folder' }]
      : add.map(a => ({ ...a, label: 'Replace · ' + a.label }))),
    ...(entry ? [{ id: 'divider' }, { id: 'move', label: 'Move or rename…' },
      { id: 'remove', label: 'Delete', icon: trash, danger: true }] : []),
  ]
})
function action(id: string) {
  const path = subject.value?.path
  if (id === 'remove' && path) {
    emit('edit', [{ op: 'remove', path }], root)
    return
  }
  if (path && !subject.value?.folder) replace.value = path
  if (id === 'upload') input.value?.click()
  else if (id === 'import') directory.value?.click()
  else {
    name.value = id === 'move' ? path || '' : join(folder.value, '')
    modal.value = id
  }
}
function submit() {
  const path = name.value.trim()
  if (!path) return
  const move = modal.value === 'move'
  const change: Change = move ? { op: 'move', path: subject.value!.path, dest: path }
    : modal.value === 'folder' ? { op: 'mkdir', path } : { op: 'add', path, content: '' }
  modal.value = ''
  folded.value.clear()
  emit('edit', [change], change.op === 'mkdir' || (move && subject.value?.folder) ? root : path)
}
async function upload(files: File[], target = folder.value, dest = replace.value) {
  if (!files.length || props.disabled || !props.personal) return
  try {
    if (dest && files.length !== 1) throw Error('Choose one replacement file')
    if (files.reduce((sum, f) => sum + f.size, 0) > 64 * 1024 ** 2) throw Error('File limit is 64 MiB')
    const changes = await Promise.all(files.map(async f => ({
      op: dest ? 'write' as const : 'add' as const,
      path: dest || join(target, f.webkitRelativePath || f.name),
      content: base64(new Uint8Array(await f.arrayBuffer())),
    })))
    modal.value = ''
    folded.value.clear()
    emit('edit', changes, changes[0].path)
  } catch (error) { reportActionError('Couldn’t add files.', error) }
}
function selected(event: Event) {
  const el = event.target as HTMLInputElement
  upload(Array.from(el.files || []))
  el.value = ''
}
async function asset(id: number) {
  picker.value = undefined
  try {
    const media = await getMediaItem(id)
    const response = await fetch(getMediaFileUrl(id))
    if (!response.ok) throw Error('Couldn’t read the asset')
    await upload([new File([await response.blob()], leaf(media.file_path?.replaceAll('\\','/') || `asset-${id}.${media.file_format}`))])
  } catch (error) { reportActionError('Couldn’t import asset.', error) }
}
function paste(event: ClipboardEvent) {
  const data = event.clipboardData
  if (!data) return
  upload(data.files.length ? Array.from(data.files) : [new File([data.getData('text/plain')], 'notes.txt')])
}
</script>

<template>
  <div ref="anchor" class="min-h-0 flex-1 overflow-auto" @dragover.prevent @drop.prevent="upload(Array.from($event.dataTransfer?.files || []), '', '')">
    <div class="mb-2 flex items-center justify-between px-2 text-ctl font-medium">
      Files
      <IconButton v-if="personal" title="Add file or folder" aria-label="Add file or folder" :disabled="disabled" @click="show($event)">
        <PlusIcon class="h-icon-nav w-icon-nav" />
      </IconButton>
    </div>
    <div v-for="entry in rows" :key="entry.path" class="group flex items-center rounded-md text-ctl"
      :class="file === entry.path ? 'bg-selection/15 text-content' : 'text-content-secondary hover:bg-overlay-subtle'"
      :style="{ paddingLeft: (entry.path.split('/').length - 1) * 14 + 'px' }"
      @contextmenu.prevent="entry.path !== root && show($event, entry)">
      <button class="flex min-h-8 min-w-0 flex-1 items-center gap-1.5 text-left coarse:min-h-11" :title="entry.path" :disabled="disabled"
        @click="entry.folder ? folded.has(entry.path) ? folded.delete(entry.path) : folded.add(entry.path) : emit('open',entry.path)">
        <span class="w-4 shrink-0">
          <component :is="folded.has(entry.path) ? ChevronRightIcon : ChevronDownIcon" v-if="entry.folder" class="size-4" />
        </span>
        <component :is="entry.folder ? folded.has(entry.path) ? FolderIcon : FolderOpenIcon : imageType(entry.path) ? PhotoIcon : /\.(py|json|js)$/.test(entry.path) ? CodeBracketIcon : DocumentTextIcon"
          class="size-4 shrink-0" :class="file === entry.path ? 'text-selection' : 'text-content-tertiary'" />
        <span class="truncate">{{ leaf(entry.path) }}</span>
      </button>
      <OverflowButton v-if="personal && entry.path !== root" :disabled="disabled" :label="'Manage ' + entry.path" class="opacity-0 focus:opacity-100 group-hover:opacity-100 coarse:opacity-100" @click="show($event,entry)" />
    </div>
    <input ref="input" type="file" :multiple="!replace" hidden @change="selected" />
    <input ref="directory" type="file" webkitdirectory multiple hidden @change="selected" />
    <ActionMenu v-if="menu" :position="menu" :actions="actions" @select="action" @close="menu = undefined" />
    <Modal :show="!!modal" size="sm" @close="modal = ''">
      <template #header>{{ ({ file:'New file', folder:'New folder', move:'Move or rename', asset:'From Assets', paste:'Paste' })[modal] }}</template>
      <div v-if="modal === 'asset'" class="flex gap-2 p-5">
        <Button v-for="kind in (['image','video','audio'] as const)" :key="kind" variant="secondary" @click="picker = kind; modal = ''">{{ kind }}</Button>
      </div>
      <div v-else-if="modal === 'paste'" class="p-5">
        <textarea autofocus class="w-full rounded-md bg-field p-3" placeholder="Paste text or an image here" @paste.prevent="paste" />
      </div>
      <form v-else class="flex flex-col gap-4 p-5" @submit.prevent="submit">
        <label class="text-ctl">Path inside the skill
          <input v-model="name" autofocus class="mt-2 w-full rounded-md bg-field p-2 font-mono" placeholder="references/notes.md" />
        </label>
        <Button class="self-end" @click="submit">{{ modal === 'move' ? 'Save' : 'Create' }}</Button>
      </form>
    </Modal>
    <MediaPickerPopover v-if="picker" :accept="picker" :anchor-el="anchor || null" :allow-video-frames="false" :show-drop-hint="false"
      @pick="asset" @browse="picker = undefined; input?.click()" @close="picker = undefined" />
  </div>
</template>
