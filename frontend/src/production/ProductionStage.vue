<template>
  <!-- Out to the split view's edges: the editor has bars of its own. -->
  <div
    ref="rootRef"
    class="relative -mx-3 -mt-3 flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
    data-testid="production-stage"
    :data-mode="editing ? 'edit' : 'watch'"
    :data-panel="panel"
    @pointerenter="pointerInside = true"
    @pointerleave="pointerInside = false"
  >
    <!-- In the split view's header: in and out of the editor, and keeping what was changed. -->
    <Teleport v-if="actionsTarget" :to="actionsTarget">
      <div class="flex items-center gap-1.5 pr-1.5" data-testid="production-actions">
        <!-- On a phone the chat is a screen of its own: the way to it, and whether the agent is at work there. -->
        <IconButton v-if="isCompact" :title="agentWorking ? 'The agent is working. Go to the chat' : 'Go to the chat'" :aria-label="agentWorking ? 'The agent is working. Go to the chat' : 'Go to the chat'" size="lg" class="relative" data-testid="production-to-chat" @click="emit('chat')">
          <ChatBubbleLeftEllipsisIcon class="h-icon-canvas w-icon-canvas" />
          <span v-if="agentWorking" class="absolute right-1.5 top-1.5 h-2 w-2 animate-pulse-soft rounded-full bg-accent-hi" />
        </IconButton>
        <Spinner v-if="state.updating && !state.saving && editor.dirty.value" size="sm" class="text-content-muted" />
        <template v-if="editor.dirty.value || state.saving">
          <Button v-if="editing" variant="ghost" size="sm" title="Drop the changes since the last version" :disabled="state.saving || !editor.dirty.value" @click="editor.reset()">Discard</Button>
          <Button variant="secondary" size="sm" :loading="state.saving" :disabled="state.saving || !editor.dirty.value" data-testid="production-save" @click="save()">Save version</Button>
          <IconButton title="More ways to save" aria-label="More ways to save" :disabled="state.saving || !editor.dirty.value" data-testid="production-save-more" @click.stop="openSaveMenu"><ChevronDownIcon class="h-icon-inline w-icon-inline" /></IconButton>
        </template>
        <Button v-if="editing" variant="primary" size="sm" :title="editor.dirty.value ? 'Save and go back to watching' : 'Back to watching'" :disabled="state.saving" data-testid="production-done" @click="done">Done</Button>
        <Button v-else variant="primary" size="sm" :disabled="locked" :title="locked ? 'Another version of this video is being saved' : undefined" data-testid="production-edit" @click="setEditing(true)">{{ locked ? 'Saving…' : 'Edit' }}</Button>
      </div>
    </Teleport>

    <!-- It keeps a good part of the height: with many tracks they scroll, and only on a small screen does it give way further. -->
    <div class="flex min-w-0 flex-[1_1_auto]" :style="{ flexBasis: `${pictureRoom}px`, minHeight: `${pictureLeast}px` }">
      <ProductionViewer class="flex-1" />
      <div v-if="panel === 'beside'" ref="panelRef" class="custom-scrollbar w-80 flex-none overflow-y-auto overflow-x-hidden border-l border-edge-subtle bg-surface" data-testid="production-panel">
        <PanelHead :tab="tab" :tabs="tabs" @tab="wantedTab = $event" @close="setPanel(false)" />
        <div v-if="tab !== 'video'" class="px-4 pb-4 pt-1" :inert="state.making || undefined" :class="state.making ? 'opacity-50 transition-opacity delay-150' : ''"><SelectionPanel :title="title" :tab="tab" @refer="emit('refer', $event)" @menu="menu = $event" /></div>
        <div v-else class="px-4 py-3"><WholeVideo :media-id="mediaId" /></div>
      </div>
    </div>

    <div ref="middleRef" class="flex-none bg-surface">
      <ProductionTransport v-show="!cramped" :class="tall ? 'py-1.5' : 'py-0.5'" :scrubber="!editing || panel === 'below'" />
      <template v-if="editing">
        <!-- It is in the shot's menu too: it leaves the room to an error, and on a small screen to the picture. -->
        <div v-if="flat && !state.error && !state.failure && box.height >= 360" class="flex items-center gap-2 border-t border-edge-subtle px-3 py-1.5 text-xs text-content-secondary" data-testid="production-flat">
          <span class="min-w-0 flex-1 truncate">This clip has {{ flat.cuts.length + 1 }} shots in it.</span>
          <Button variant="secondary" size="sm" @click="editor.splitAtCuts(flat.id, flat.cuts)">Split into shots</Button>
          <IconButton title="Dismiss" aria-label="Dismiss" @click="session.flatSeen = true"><XMarkIcon class="h-icon-inline w-icon-inline" /></IconButton>
        </div>
        <div v-if="state.error || state.failure || orphans.length" class="space-y-2 overflow-y-auto border-t border-edge-subtle px-3 py-2" :style="{ maxHeight: `${Math.max(36, box.height * 0.15)}px` }">
          <div v-if="state.error" class="space-y-0.5 text-xs" role="alert" data-testid="production-error" :title="state.error.line ? `Line ${state.error.line}` : undefined">
            <div class="font-medium text-red-400">Couldn't update the video</div>
            <div class="break-words font-mono text-[11px] text-content-secondary">{{ state.error.error }}</div>
          </div>
          <div v-else-if="state.failure" class="text-xs text-red-400" role="alert">{{ state.failure }}</div>

          <div v-if="orphans.length" class="flex items-center justify-between gap-2 text-xs text-content-secondary" data-testid="production-orphans">
            <span class="min-w-0">{{ orphans.length === 1 ? 'One change' : `${orphans.length} changes` }} no longer {{ orphans.length === 1 ? 'matches' : 'match' }} anything.</span>
            <Button variant="ghost" size="sm" class="flex-none" @click="discardStray">Discard</Button>
          </div>
        </div>
        <div v-if="panel === 'closed'" ref="barRef" class="border-t border-edge-subtle" @focusin="typingInBar = ($event.target as HTMLElement).tagName === 'TEXTAREA'" @focusout="typingInBar = false">
          <ShotBar :inert="state.making || undefined" :class="state.making ? 'opacity-50 transition-opacity delay-150' : ''" :open="group" :narrow="box.width < 460" @open="openGroup" @panel="setPanel(true)" @refer="refer" @ask="askAbout" @say="sayCaption" @menu="menu = $event" />
        </div>
      </template>
    </div>
    <template v-if="editing && panel !== 'below'">
      <!-- The one part that gets smaller when there is no room for all of it. -->
      <div v-show="!cramped" class="flex min-w-0 shrink-[1000] border-t border-edge-subtle bg-surface px-2" :class="tall ? 'pt-1.5' : 'pt-0.5'" :style="{ minHeight: `${tracksLeast}px` }">
        <ProductionTimeline ref="stripRef" class="flex-1" :tall="tall" :sheet-height="sheetHeight" @menu="menu = $event" @add="openAdd" @open="openPart" />
      </div>
      <div v-show="!cramped" class="flex-none bg-surface px-2 pb-1" :class="tall ? 'pt-1.5' : 'pt-0.5'">
        <TimelineToolbar
          :can-zoom-in="stripRef?.canZoomIn ?? false"
          :can-zoom-out="stripRef?.canZoomOut ?? false"
          :narrow="box.width < (isCoarsePointer ? 640 : 500)"
          :wide="box.width >= (isCoarsePointer ? 1000 : 920)"
          @add="openAdd"
          @swap="swapSelected"
          @zoom="stripRef?.zoomBy($event)"
          @fit="stripRef?.fitAll()"
        />
      </div>
    </template>

    <!-- With no room beside the picture, the panel takes the strip's place and the picture stays in view. -->
    <div v-if="panel === 'below'" ref="panelRef" class="custom-scrollbar h-1/2 flex-none overflow-y-auto overflow-x-hidden border-t border-edge-subtle bg-surface" data-testid="production-panel">
      <PanelHead :tab="tab" :tabs="tabs" @tab="wantedTab = $event" @close="setPanel(false)" />
      <div v-if="tab !== 'video'" class="px-4 pb-4 pt-1" :inert="state.making || undefined" :class="state.making ? 'opacity-50 transition-opacity delay-150' : ''"><SelectionPanel :title="title" :tab="tab" @refer="emit('refer', $event)" @menu="menu = $event" /></div>
      <div v-else class="px-4 py-3"><WholeVideo :media-id="mediaId" /></div>
    </div>

    <!-- One group of properties, over the value in the bar that opened it. -->
    <div
      v-if="group && panel === 'closed' && editing"
      ref="popRef"
      class="absolute z-chrome max-w-[calc(100%-16px)] overflow-y-auto overscroll-contain rounded-lg border border-edge-subtle bg-surface p-3 shadow-lg"
      :style="popStyle"
      data-testid="production-pop"
    >
      <SelectionPanel :inert="state.making || undefined" :class="state.making ? 'opacity-50 transition-opacity delay-150' : ''" :title="title" :only="group" :no-words="box.width >= 460" />
    </div>

    <ActionMenu v-if="menu" :x="menu.x" :y="menu.y" :actions="menuActions" @close="menu = null" />
    <ActionMenu v-if="saveMenu" :x="saveMenu.x" :y="saveMenu.y" :actions="saveActions" @close="saveMenu = null" />
    <AddMenu v-if="adding" :x="adding.x" :y="adding.y" :can-paste="session.copied.length > 0" :off="{ captions: noCaptions }" @pick="add" @close="adding = null" />
    <ClipPicker ref="pickerRef" :media-id="mediaId" />
    <TakePeek />
  </div>
</template>

<script setup lang="ts">
// A video built from clips, in the chat's split view. Watching, it is a player.
// Editing, the strip runs under the picture and the selected part's
// properties are one line over it, or a panel beside the picture: open from
// the start where the picture leaves that room empty, else when asked for.
import { computed, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import ActionMenu from '../components/ActionMenu.vue'
import { ChatBubbleLeftEllipsisIcon, ChevronDownIcon, XMarkIcon } from '@heroicons/vue/24/outline'
import Button from '../components/ui/Button.vue'
import IconButton from '../components/ui/IconButton.vue'
import Spinner from '../components/ui/Spinner.vue'
import { useBackOverride } from '../composables/useBackOverride'
import { useViewport } from '../composables/useViewport'
import { useLightDismiss } from '../composables/useLightDismiss'
import { addToast, reportActionError } from '../composables/useToasts'
import { consumeEscape, hasEscapeLayer } from '../utils/escapeLayers'
import ProductionViewer from './ProductionViewer.vue'
import ProductionTransport from './ProductionTransport.vue'
import TimelineToolbar from './TimelineToolbar.vue'
import ProductionTimeline from './ProductionTimeline.vue'
import SelectionPanel from './SelectionPanel.vue'
import PanelHead from './PanelHead.vue'
import ShotBar from './ShotBar.vue'
import ClipPicker from './ClipPicker.vue'
import TakePeek from './TakePeek.vue'
import WholeVideo from './WholeVideo.vue'
import { tabOf, tabsFor, type PanelTab } from './panelTabs'
import { panelChoice, rememberPanel } from './panelChoice'
import { typedAway, videoEditorOnScreen } from './session'
import { createProductionEditor, provideEditor } from './useProductionEditor'
import { discardOrphans } from './edits'
import { canDuplicate, canSeparate, cutsInside } from './adding'
import { fetchCuts, type SavedVersion } from './api'
import type { AudioItem, PanelGroup, TimelineItem } from './types'
import type { Held } from './history'
import { allItems, readableWarnings, referenceFor, rowsOf, swapLabel, wholeTemplate } from './timeline'
import { TEMPLATE_NAMES, severalLabel, type Addable } from './elements'
import AddMenu from './AddMenu.vue'

const props = defineProps<{
  mediaId: number
  assetId: number | null
  chatId?: number | string | null
  title?: string | null
  /** The agent is at work in this chat. */
  agentWorking?: boolean
  /** Where in the split view's header the editor's buttons go. */
  actionsTarget?: HTMLElement | null
}>()
const emit = defineEmits<{
  saved: [result: SavedVersion]
  /** A part of the video for the next message, a ready request, or both. */
  refer: [reference: Partial<ReturnType<typeof referenceFor>> & { ask?: string }]
  /** Back to the conversation. */
  chat: []
}>()
const { isCompact, isCoarsePointer } = useViewport()

const editor = createProductionEditor({
  mediaId: () => props.mediaId,
  assetId: () => props.assetId,
  chatId: () => props.chatId ?? null,
})
provideEditor(editor)
const state = editor.state
const session = editor.session
const { editing, locked } = editor
onMounted(() => { void editor.load() })
// After the fields in it are gone: they hand over what was still being typed.
onUnmounted(() => editor.dispose())

// ---- watching and editing ---------------------------------------------------------------
// Editing happens in the chat: everything around the video stays as it is.

watch(() => editing.value, on => { videoEditorOnScreen.value = on }, { immediate: true })
// A page that is left stays alive behind the next one.
onActivated(() => { videoEditorOnScreen.value = editing.value })
onDeactivated(() => { videoEditorOnScreen.value = false })
onBeforeUnmount(() => { videoEditorOnScreen.value = false })
function setEditing(on: boolean) {
  group.value = null
  session.editing = on
}
useBackOverride(() => editing.value, () => setEditing(false))

// ---- a video that was already cut together ----------------------------------------------
// Several shots in one file come in as one; opening it for editing offers to take it apart.

const cuts = ref<number[]>([])
watch(() => editing.value && !!state.timeline?.plain_clip, async (look) => {
  if (!look || cuts.value.length || session.flatSeen) return
  try { cuts.value = await fetchCuts(props.mediaId) } catch { /* It stays one shot. */ }
}, { immediate: true })
const flat = computed(() => {
  const main = rowsOf(state.timeline).main
  if (session.flatSeen || !state.timeline?.plain_clip || main.length !== 1) return null
  const inside = cutsInside(main[0], cuts.value)
  return inside.length ? { id: main[0].id, cuts: inside } : null
})
async function splitAtItsCuts(id: string) {
  const it = rowsOf(state.timeline).main.find(m => m.id === id)
  if (it?.kind !== 'clip') return
  try {
    const found = cutsInside(it, await fetchCuts(it.media_id))
    if (found.length) editor.splitAtCuts(id, found)
    else addToast('This shot has no cuts in it.', 'info')
  } catch (error) { reportActionError("Couldn't look for cuts.", error) }
}

async function takeOutPauses(id: string) {
  try {
    if (!await editor.tighten(id)) addToast('No long pauses in it.', 'info')
  } catch (error) { reportActionError("Couldn't take out the pauses.", error) }
}

// ---- layout ----------------------------------------------------------------------------

const PANEL = 320
const rootRef = ref<HTMLElement | null>(null)
const stripRef = ref<InstanceType<typeof ProductionTimeline> | null>(null)
const middleRef = ref<HTMLElement | null>(null)
/** The stage, and what is between the picture and the tracks. */
const box = reactive({ width: 0, height: 0, middle: 0 })
const tall = computed(() => box.height >= 780)
let observer: ResizeObserver | null = null
onMounted(() => {
  const measure = () => {
    box.width = rootRef.value?.clientWidth || 0
    box.height = rootRef.value?.clientHeight || 0
    box.middle = middleRef.value?.offsetHeight || 0
  }
  measure()
  if (typeof ResizeObserver === 'undefined' || !rootRef.value) return
  observer = new ResizeObserver(measure)
  observer.observe(rootRef.value)
  if (middleRef.value) observer.observe(middleRef.value)
})
onBeforeUnmount(() => observer?.disconnect())

/** What the picture keeps when there are more tracks than fit; less with the keyframes open. */
const pictureRoom = computed(() => Math.round(box.height * (session.keyframes ? 0.28 : 0.35)))
/** The least of each on a small screen. The bar under the tracks (52 px) is always there, before any of the picture. */
const tracksLeast = computed(() => Math.min(tall.value ? 120 : 97, box.height * 0.22))
const pictureLeast = computed(() => Math.max(0, Math.min(120, box.height * 0.18, box.height - box.middle - tracksLeast.value - 52)))
/** The most the dope sheet takes: the ruler, the shots, a row and the bar under them (195 px) are in view with it. */
const sheetHeight = computed(() => Math.round(Math.min(box.height * 0.3, box.height - pictureRoom.value - box.middle - 195)))

const aspect = computed(() => {
  const doc = state.timeline
  return doc && doc.width > 0 && doc.height > 0 ? doc.width / doc.height : 16 / 9
})
/** The panel would only take room the picture leaves empty. */
const roomy = computed(() => {
  const height = box.height - (tall.value ? 260 : 220)
  const fitted = (w: number, h: number) => Math.min(w, h * aspect.value)
  return fitted(box.width - PANEL, height) >= 0.98 * fitted(box.width, height - 56)
})
const shape = computed(() => (aspect.value > 1.2 ? 'wide' : 'tall'))
const panelOpen = computed(() => panelChoice[shape.value] ?? roomy.value)
const panel = computed<'none' | 'closed' | 'beside' | 'below'>(() => {
  if (!editing.value || !state.timeline) return 'none'
  // The bar stays while words are typed in it, whatever a keyboard leaves of the screen.
  if (typingInBar.value) return 'closed'
  // Too narrow for both, it opens in the strip's place, and only for as long as it is wanted.
  if (box.width < PANEL + 280) return below.value ? 'below' : 'closed'
  return panelOpen.value ? 'beside' : 'closed'
})
// The panel keeps the tab it is on from part to part, where the next one has it too.
const wantedTab = ref<PanelTab>('part')
const tabs = computed(() => tabsFor(editor.selectedItem.value, (state.timeline?.removed?.length || 0) + readableWarnings(state.timeline).length))
const tab = computed<PanelTab>(() => (tabs.value.some(t => t.value === wantedTab.value) ? wantedTab.value : tabs.value[0].value))
const below = ref(false)
const typingInBar = ref(false)
/** A keyboard over the screen: the picture and the words being typed, and nothing else. */
const cramped = computed(() => typingInBar.value && box.height < 420)
function setPanel(open: boolean) {
  group.value = null
  if (box.width < PANEL + 280) below.value = open
  else rememberPanel(shape.value, open)
}

// ---- one group over the bar -------------------------------------------------------------

const group = ref<PanelGroup | null>(null)
const barRef = ref<HTMLElement | null>(null)
const popRef = ref<HTMLElement | null>(null)
const popStyle = ref<Record<string, string>>({})
/** The value in the bar the group was opened from. */
let popAt: HTMLElement | null = null
function openGroup(next: PanelGroup | null, at?: HTMLElement | null) {
  // With a keyboard over half the screen there is no room for words to float: the panel has them.
  if (next === 'text' && isCompact.value) {
    setPanel(true)
    // Wider, the words are typed in the bar and this is for their look: no keyboard for that.
    if (box.width < 460) void nextTick(focusWords)
    return
  }
  group.value = next
  popAt = at || null
  placeGroup()
}
function placeGroup() {
  const next = group.value
  const root = rootRef.value?.getBoundingClientRect()
  const bar = barRef.value?.getBoundingClientRect()
  if (!next || !root || !bar) return
  // A clip's whole length wants more room than a slider, and a finger more than a pointer.
  const width = Math.min(next === 'timing' ? 420 : isCompact.value ? 380 : 288, root.width - 16)
  const left = Math.max(8, Math.min(root.width - width - 8, (popAt?.isConnected ? popAt : barRef.value!).getBoundingClientRect().left - root.left))
  // Never taller than the room above the bar: a long group (the words' look) scrolls.
  const room = Math.max(160, bar.top - root.top - 14)
  popStyle.value = { width: `${width}px`, left: `${left}px`, bottom: `${root.bottom - bar.top + 6}px`, maxHeight: `${room}px` }
}
// A keyboard coming up moves the bar; the group stays right over it.
watch(() => [box.width, box.height], () => { if (group.value) void nextTick(placeGroup) })
useLightDismiss({
  isOpen: () => !!group.value,
  inside: () => [popRef.value, barRef.value],
  insideSelector: '.editor-picker',
  close: () => { group.value = null },
  // The press goes on to what it was meant for: another shot, or play.
  consume: false,
})
watch(() => [state.selected, state.focus] as const, async ([, focus], [was]) => {
  group.value = null
  if (focus === 'transition') wantedTab.value = 'part'
  // A part picked while the whole video's settings were open is what is wanted now.
  else if (wantedTab.value === 'video' && state.selected !== was) wantedTab.value = 'part'
  // A join picked on the strip shows its transition.
  if (focus !== 'transition' || panel.value !== 'closed') return
  await nextTick()
  openGroup('transition', barRef.value?.querySelector<HTMLElement>('[data-group="transition"]'))
})

/** A double click on a part goes to what is changed in it most: the part of the clip it plays, its words, its volume. */
async function openPart(id: string) {
  const it = allItems(state.timeline).find(i => i.id === id)
  if (!it) return
  editor.select(id)
  if (it.kind === 'text') { state.typing = id; return }
  if (panel.value !== 'closed') { wantedTab.value = tabOf(it, it.kind === 'audio' ? 'sound' : 'timing'); panelRef.value?.scrollTo({ top: 0 }); return }
  await nextTick()
  const name = it.kind === 'audio' ? 'sound' : 'timing'
  openGroup(name, barRef.value?.querySelector<HTMLElement>(`[data-group="${name}"]`))
}

function askAbout(text: string) {
  const it = editor.selectedItem.value
  if (it) emit('refer', { ...referenceFor(it, props.title), ask: text })
}

/** The narrator's line said again with the words its caption has now. */
function sayCaption(line: AudioItem, words: string) {
  emit('refer', { ...referenceFor(line, props.title), ask: `Record this line again in the same voice, and use it in place of the old one: "${words.trim()}"` })
}

function refer() {
  const it = editor.selectedItem.value
  if (!it) return
  emit('refer', referenceFor(it, props.title))
  addToast('Added to your message', 'success')
}

// ---- a part's menu: the way to do by tap what a drag or a key does ----------------------

const menu = ref<{ x: number; y: number; id: string } | null>(null)
/** Shows what is said in them as it is said. */
function captions(list: TimelineItem[]) {
  const said = editor.uncaptioned.value.filter(v => list.some(i => i.id === v.id))
  const what = said.every(v => v.kind === 'audio') ? 'line' : 'shot'
  return said.length ? [{ id: 'captions', label: said.length > 1 ? `Caption these ${said.length} ${what}s` : `Caption this ${what}`, action: () => editor.addCaptions(said) }] : []
}
/** Why there is nothing to caption, when there is not. */
const noCaptions = computed(() => {
  if (editor.uncaptioned.value.length) return ''
  if (editor.said.speakers.value.length) return 'Everything said has captions'
  return editor.said.voices.value.some(v => editor.said.speech.value[v.media_id]?.state === 'unclear') ? 'No words for this language yet' : 'Nobody speaks in this video'
})
function loop(ids: string[]) {
  const on = ids.length === state.loopParts.length && ids.every(i => state.loopParts.includes(i))
  return { id: 'loop', label: on ? 'Stop looping' : ids.length > 1 ? 'Loop these' : 'Loop this part', action: () => editor.loopParts(on ? [] : ids) }
}
const menuActions = computed(() => {
  const id = menu.value?.id
  const it = allItems(state.timeline).find(i => i.id === id)
  if (!id || !it) return []
  const several = editor.selectedItems.value
  if (several.length > 1 && several.some(i => i.id === id)) {
    return [
      { id: 'refer', label: 'Refer in chat', action: () => several.forEach(i => emit('refer', referenceFor(i, props.title))) },
      { id: 'copy', label: 'Copy', shortcut: 'Ctrl C', action: () => editor.copy() },
      loop(several.map(i => i.id)),
      ...captions(several),
      { id: 'divider' },
      { id: 'remove', label: wholeTemplate(state.timeline, several) ? `Remove the whole ${severalLabel(state.timeline, several).toLowerCase()}` : `Remove ${severalLabel(state.timeline, several)}`, shortcut: 'Del', danger: true, action: () => editor.removeSelected() },
    ]
  }
  const main = rowsOf(state.timeline).main
  const at = main.findIndex(m => m.id === id)
  // A template's part: the whole template goes (Del), or just this part.
  const group = it.template
  const remove = group
    ? [{ id: 'remove', label: `Remove the whole ${(TEMPLATE_NAMES[group.name] || 'template').toLowerCase()}`, shortcut: 'Del', danger: true, action: () => editor.removeTemplate(group.id) },
        { id: 'remove-part', label: 'Remove just this part', danger: true, action: () => editor.remove(id) }]
    : [{ id: 'remove', label: 'Remove from the video', shortcut: 'Del', danger: true, action: () => editor.remove(id) }]
  const swap = 'slot' in it ? [{ id: 'swap', label: swapLabel(it), action: () => swapPart(it) }] : []
  const refer = { id: 'refer', label: 'Refer in chat', action: () => emit('refer', referenceFor(it, props.title)) }
  // A message ready to send, about this part.
  const ask = (label: string, text: string) => ({ id: 'ask', label, action: () => { emit('refer', { ...referenceFor(it, props.title), ask: text }) } })
  const retake = it.kind === 'clip' && !it.hold ? [ask('Ask for another take', 'Make another take of this shot, and keep the ones it has.')]
    : it.kind === 'audio' ? [ask('Ask for another take', 'Make another take of this sound, and keep the ones it has.')] : []
  const trims = [
    { id: 'trim-start', label: 'Trim start to the playhead', shortcut: 'Q', disabled: !editor.trimmable.value, action: () => editor.trimToPlayhead('start') },
    { id: 'trim-end', label: 'Trim end to the playhead', shortcut: 'W', disabled: !editor.trimmable.value, action: () => editor.trimToPlayhead('end') },
  ]
  const copied = { id: 'copy', label: 'Copy', shortcut: 'Ctrl C', action: () => { editor.select(id); editor.copy() } }
  const twin = { id: 'duplicate', label: 'Duplicate', shortcut: 'Ctrl D', action: () => { editor.duplicate(id) } }
  const looped = loop([id])
  const apart = canSeparate(it) ? [{ id: 'separate', label: 'Separate its sound', action: () => editor.separateSound(id) }] : []
  const tighten = it.kind === 'audio' || (it.kind === 'clip' && it.has_audio && !it.hold && !it.mute)
    ? [{ id: 'tighten', label: 'Take out the pauses', action: () => takeOutPauses(id) }] : []
  const cut = { id: 'split', label: 'Split at the playhead', shortcut: 'S', disabled: editor.splitAt.value == null, action: () => editor.split() }
  if (at < 0) return [refer, ...retake, { id: 'divider' }, ...(it.kind === 'audio' ? [cut] : []), ...trims, ...tighten, ...(it.track === 'V2' ? [] : [...(canDuplicate(it) ? [copied, twin] : []), looped]), ...captions([it]), ...swap, { id: 'divider' }, ...remove]
  return [
    refer,
    ...retake,
    { id: 'divider' },
    cut,
    ...trims,
    ...tighten,
    ...(it.kind === 'clip' && !it.hold ? [{ id: 'cuts', label: 'Split at its cuts', action: () => splitAtItsCuts(id) }] : []),
    ...apart,
    ...captions([it]),
    copied,
    twin,
    looped,
    ...swap,
    { id: 'after', label: 'Add clips after this…', action: () => pickClips('image', ids => editor.addClips(ids, id)) },
    { id: 'divider' },
    { id: 'left', label: 'Move left', disabled: at === 0, action: () => editor.moveItem(id, at - 1) },
    { id: 'right', label: 'Move right', disabled: at === main.length - 1, action: () => editor.moveItem(id, at + 1) },
    { id: 'divider' },
    ...remove,
  ]
})

// ---- adding ------------------------------------------------------------------------------

const pickerRef = ref<InstanceType<typeof ClipPicker> | null>(null)
const adding = ref<{ x: number; y: number; at: HTMLElement } | null>(null)
let addedFrom: HTMLElement | null = null
function openAdd(at: HTMLElement) {
  const r = at.getBoundingClientRect()
  addedFrom = at
  adding.value = { x: r.left, y: r.top - 8, at }
}
function swapSelected(at: HTMLElement) {
  const it = editor.selectedItem.value
  if (!it || !('slot' in it)) return
  addedFrom = at
  swapPart(it)
}
/** Another of its kind in its place. */
function swapPart(it: TimelineItem) {
  pickClips(it.kind === 'audio' ? 'audio' : it.kind === 'still' ? 'still' : 'video', ids => editor.swapClip(it.id, ids[0]))
}
function pickClips(accept: 'image' | 'video' | 'audio' | 'still', done: (mediaIds: number[]) => void, one = false) {
  pickerRef.value?.open(accept, addedFrom && document.contains(addedFrom) ? addedFrom : rootRef.value, done, one)
}
function add(what: 'paste' | 'clips' | 'layer' | 'sound' | 'ask-music' | Addable) {
  if (what === 'paste') editor.paste()
  else if (what === 'clips') pickClips('image', ids => editor.addClips(ids))
  else if (what === 'layer') pickClips('image', ids => editor.addLayer(ids[0]), true)
  else if (what === 'sound') pickClips('audio', ids => editor.addSound(ids[0]))
  else if (what === 'ask-music') emit('refer', { ask: 'Make some music that fits this video and put it under it.' })
  else if (what.add === 'words') editor.addWords()
  else if (what.add === 'captions') editor.addCaptions(editor.uncaptioned.value)
  else if ('template' in what.add) editor.addTemplate(what.add.template, what.add.params, what.add.first)
  else editor.addGraphic(what.add.type, what.add.settings)
}
// New words are typed at once.
watch(() => state.typing, async (id) => {
  if (!id) return
  state.typing = null
  await nextTick()
  if (panel.value === 'closed' && box.width < 460) openGroup('text', barRef.value?.querySelector<HTMLElement>('[data-group="text"]'))
  await nextTick()
  focusWords()
})
function focusWords() {
  const field = rootRef.value?.querySelector<HTMLTextAreaElement>('[data-testid="production-words"]')
  field?.focus()
  field?.select()
}

// Another part starts at the top of its panel, where its name is; a transition scrolls to its own group.
const panelRef = ref<HTMLElement | null>(null)
watch(() => state.selected, () => {
  if (state.focus !== 'transition') panelRef.value?.scrollTo({ top: 0 })
})

// ---- actions ---------------------------------------------------------------------------

const orphans = computed(() => state.timeline?.orphans || [])
function discardStray() {
  const list = orphans.value
  editor.edit(e => discardOrphans(e, list))
}

const saveMenu = ref<{ x: number; y: number } | null>(null)
const saveActions = [
  { id: 'version', label: 'Save version', action: () => save() },
  { id: 'new', label: 'Save as a new video', action: () => save(true) },
]
function openSaveMenu(e: MouseEvent) {
  const r = (e.currentTarget as HTMLElement).getBoundingClientRect()
  saveMenu.value = { x: Math.max(8, r.right - 200), y: r.bottom + 4 }
}
/** The save on its way: another one, or a download, waits for it. */
let saving: Promise<SavedVersion | null> | null = null
function save(asNew = false, only?: Held): Promise<SavedVersion | null> {
  return saving ||= saveNow(asNew, only).finally(() => { saving = null })
}
/** What was changed is kept as a version, and the video plays. */
async function done() {
  await editor.allHere()
  if (editor.dirty.value && !await save()) return
  // Something was changed while it was saved: not done yet.
  if (!editor.dirty.value) setEditing(false)
}
/** What is on screen as a file: the version it is saved in, null when it could not be saved. */
const savedMedia = () => editor.savedMedia(async what => {
  if (saving) { await saving; return true }
  return save(false, what)
})
async function saveNow(asNew: boolean, only?: Held): Promise<SavedVersion | null> {
  try {
    const saved = await editor.saveVersion(asNew ? 'A video of its own' : 'Edited by hand', asNew, only)
    if (!saved) return null
    addToast(asNew ? 'Saved as a new video. The original is as it was.' : `Saved version ${saved.revision_number}`, 'success')
    emit('saved', saved)
    return saved
  } catch (error: any) {
    addToast(error?.response?.data?.detail || "Couldn't save the version", 'error')
    return null
  }
}

// ---- keys ------------------------------------------------------------------------------
// The editor's keys work while the pointer or the focus is in it, and never
// while a field has the focus (the chat's composer shares the page). Handled
// keys are taken before the split view sees them, so Space and the arrows
// act once, here.

const pointerInside = ref(false)
const FIELD = 'input:not([type="range"]),textarea,select,[contenteditable]:not([contenteditable="false"])'
let spaceTaken = false
/** The key held down since it took keyframes out: until it is let go, it does nothing else. */
let deleteHeld: string | null = null
/** The dope sheet is there to be seen, with rows in it. */
const sheetShown = computed(() => editing.value && session.keyframes && panel.value !== 'below' && !cramped.value && editor.sheetItems.value.length > 0)

function ours(e: KeyboardEvent): boolean {
  const root = rootRef.value
  if (!root || e.defaultPrevented || (e.altKey && !/^Arrow(Left|Right)$/.test(e.key)) || hasEscapeLayer()) return false
  const target = e.target as HTMLElement | null
  if (target?.closest?.(FIELD)) { typedAway.on = false; return false }
  if (typedAway.on) return false
  const active = document.activeElement as HTMLElement | null
  if (active && root.contains(active)) return true
  // The pointer is over the editor and the focus is nowhere in particular, or around it.
  return pointerInside.value && (!active || active === document.body || active.contains(root))
}

function onKeydown(e: KeyboardEvent) {
  if (e.repeat && e.key === deleteHeld) { e.preventDefault(); e.stopPropagation(); return }
  if (e.key === deleteHeld) deleteHeld = null
  // A drag under way is what Escape stops first.
  if (e.key === 'Escape' && editor.keyDrag.cancel) { consumeEscape(e); editor.keyDrag.cancel(); return }
  // Escape lets go of a field or a popover, and never of the editor: Done does that.
  if (e.key === 'Escape' && editing.value && !e.defaultPrevented && !hasEscapeLayer()) {
    const field = (e.target as HTMLElement | null)?.closest?.<HTMLElement>(FIELD)
    if ((field && rootRef.value?.contains(field)) || ours(e)) {
      consumeEscape(e)
      if (group.value) group.value = null
      else if (field) field.blur()
      else if (state.keys.length) state.keys = []
      else if (state.picked.length) editor.select(state.selected)
      return
    }
  }
  if (!ours(e)) return
  const mod = e.ctrlKey || e.metaKey
  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key
  const take = () => { e.preventDefault(); e.stopPropagation() }
  const doc = state.timeline
  // Only watching, nothing changes by a key.
  if (!editing.value && (mod || key === 'Delete' || key === 'Backspace')) return
  // What is typed is meant for what is on its way, and nothing is to be done to what was picked before.
  if (state.making && (!mod || /^[dxc]$/.test(key))) return take()
  // From word to word, as in text.
  if ((mod || e.altKey) && (key === 'ArrowLeft' || key === 'ArrowRight')) {
    if (stripRef.value?.toWord(key === 'ArrowRight' ? 1 : -1)) take()
    return
  }
  if (mod) {
    if (key === 'z') { take(); if (e.shiftKey) editor.redo(); else editor.undo() }
    else if (key === 'y' && e.ctrlKey) { take(); editor.redo() }
    else if (key === 'a') { take(); editor.pickAll() }
    else if (key === 'd' && state.selected) { take(); editor.duplicate(state.selected) }
    else if (key === 's') { take(); if (!state.saving) void save() }
    // Words marked on the page are what is copied then.
    else if ((key === 'c' || key === 'x') && !getSelection()?.toString()) { if (editor.copy()) { take(); if (key === 'x') editor.removeSelected() } }
    else if (key === 'v') { if (editor.paste()) take() }
    return
  }
  if (!doc) return
  const target = e.target as HTMLElement | null
  // A control in the panel keeps Space and Enter for itself.
  const panelControl = !!target?.closest?.('[data-testid="production-panel"] button, [data-testid="production-panel"] [role="button"], summary')
  // A focused slider keeps the arrows, Home and End; the rest of the keys are the editor's. The ruler is the playhead's.
  if (target?.matches?.('input[type="range"],[role="slider"]:not([data-testid="production-ruler"])') && /^(Arrow|Home$|End$|Page)/.test(key)) return
  switch (key) {
    case ' ':
      if (panelControl) return
      take(); spaceTaken = true; editor.togglePlayback(); break
    case 'ArrowLeft': take(); if (e.shiftKey) editor.stepSeconds(-1); else editor.stepFrames(-1); break
    case 'ArrowRight': take(); if (e.shiftKey) editor.stepSeconds(1); else editor.stepFrames(1); break
    case ',': take(); editor.stepFrames(-1); break
    case '.': take(); editor.stepFrames(1); break
    case '=':
    case '+': take(); stripRef.value?.zoomBy(1.4); break
    case '-': take(); stripRef.value?.zoomBy(1 / 1.4); break
    case 'ArrowUp': take(); editor.jumpCut(-1); break
    case 'ArrowDown': take(); editor.jumpCut(1); break
    case 'Home': take(); editor.goTo(0); break
    case 'End': take(); editor.goTo(Infinity); break
    case 'j': take(); editor.shuttleBack(); break
    case 'k': take(); editor.pause(); break
    case 'l': take(); editor.play(); break
    case 'Delete':
    case 'Backspace': {
      // With the dope sheet in view, Delete is for its keys, and never takes the item.
      if (sheetShown.value) { take(); deleteHeld = key; editor.removeKeys(); break }
      if (!state.selected) return
      take(); editor.removeSelected(); break
    }
    case '[':
    case 'q': if (editing.value) { take(); editor.trimToPlayhead('start') } break
    case ']':
    case 'w': if (editing.value) { take(); editor.trimToPlayhead('end') } break
    case 's': if (editing.value) { take(); editor.split() } break
  }
}

// A focused button would also click on Space's release.
function onKeyup(e: KeyboardEvent) {
  if (e.key === deleteHeld) deleteHeld = null
  if (e.key === ' ' && spaceTaken) {
    spaceTaken = false
    e.preventDefault()
    e.stopPropagation()
  }
}

const pressed = () => { typedAway.on = false }
onBeforeUnmount(() => { if ((document.activeElement as HTMLElement | null)?.closest?.(FIELD) && rootRef.value?.contains(document.activeElement)) typedAway.on = true })
onMounted(() => {
  window.addEventListener('pointerdown', pressed, true)
  window.addEventListener('keydown', onKeydown, true)
  window.addEventListener('keyup', onKeyup, true)
})
onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', pressed, true)
  window.removeEventListener('keydown', onKeydown, true)
  window.removeEventListener('keyup', onKeyup, true)
})

defineExpose({ togglePlayback: () => editor.togglePlayback(), savedMedia, goesOn: editor.goesOn, saving: () => saving })
</script>
