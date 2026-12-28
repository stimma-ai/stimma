<template>
  <div ref="wrapRef" class="relative flex min-h-0 min-w-0 items-center justify-center overflow-hidden bg-matte">
    <div class="relative flex-none" :style="{ width: size.w + 'px', height: size.h + 'px' }">
      <div
        ref="stageRef"
        class="h-full w-full touch-none rounded-media"
        :class="grab ? (drag ? 'cursor-grabbing' : 'cursor-grab') : ''"
        data-testid="production-viewer"
        @pointerdown="onDown"
        @pointermove="onHover"
      />
      <!-- The words of the selected text, outlined where they are drawn. -->
      <div
        v-if="textBox"
        class="pointer-events-none absolute outline outline-1 outline-offset-2 outline-selection"
        :style="textBox"
        data-testid="production-text-outline"
      />
    </div>
    <div v-if="editor.state.loading && !editor.state.timeline" class="absolute inset-0 flex items-center justify-center">
      <Spinner size="lg" />
    </div>
  </div>
</template>

<script setup lang="ts">
// The picture at the video's own aspect, as large as the room allows. A click
// plays and pauses; with a shot selected that has room to move, dragging the
// picture moves it. Editing, words on the picture are taken hold of directly: a
// click selects them, another edits them, a drag places them.
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import Spinner from '../components/ui/Spinner.vue'
import { useMediaApi } from '../composables/useMediaApi'
import { Player } from './player'
import { textImageUrl } from './api'
import { useEditor } from './useProductionEditor'
import { clamp, rowsOf } from './timeline'
import { setOverride } from './edits'
import type { Rect, TextItem, VisualItem } from './types'

const editor = useEditor()
const { getMediaFileUrl, getThumbnailUrl } = useMediaApi()
const wrapRef = ref<HTMLElement | null>(null)
const stageRef = ref<HTMLElement | null>(null)
const size = reactive({ w: 0, h: 0 })

const gcd = (a: number, b: number): number => (b ? gcd(b, a % b) : a)

/** The largest picture of exactly the video's shape that fits the room, in whole pixels. */
function fit() {
  const el = wrapRef.value
  if (!el) return
  const doc = editor.state.timeline
  const W = doc && doc.width > 0 ? Math.round(doc.width) : 16
  const H = doc && doc.height > 0 ? Math.round(doc.height) : 9
  const g = gcd(W, H) || 1
  const aw = W / g
  const ah = H / g
  const k = Math.floor(Math.min(el.clientWidth / aw, el.clientHeight / ah))
  if (k >= 1 && aw <= 64 && ah <= 64) {
    size.w = k * aw
    size.h = k * ah
  } else {
    const w = Math.max(0, Math.min(el.clientWidth, (el.clientHeight * W) / H))
    size.w = Math.floor(w)
    size.h = Math.round((size.w * H) / W)
  }
}

let observer: ResizeObserver | null = null
let shown = -1
onMounted(() => {
  const p = new Player(stageRef.value!, {
    file: (id: number) => getMediaFileUrl(id),
    poster: (id: number) => getThumbnailUrl(id, 512, { mode: 'fit' }),
    text: textImageUrl,
  }, {
    onTime: (t) => {
      if (Math.abs(t - shown) > 0.004) { shown = t; editor.state.t = t }
    },
    onState: (playing) => { editor.state.playing = playing },
  })
  p.muted = editor.state.muted
  p.volume = editor.state.volume
  p.loop = editor.state.loop
  p.range = editor.loopRange.value
  editor.player.value = p
  if (editor.state.timeline) {
    p.setTimeline(editor.state.timeline)
    p.seek(editor.state.t)
  }
  if (typeof ResizeObserver !== 'undefined' && wrapRef.value) {
    observer = new ResizeObserver(fit)
    observer.observe(wrapRef.value)
  }
  fit()
})
onBeforeUnmount(() => {
  observer?.disconnect()
  // The editor can outlast the picture; its player must not play on unseen.
  editor.player.value?.destroy()
  editor.player.value = null
  editor.state.playing = false
})
watch(() => [editor.state.timeline?.width, editor.state.timeline?.height], fit)

// ---- direct manipulation --------------------------------------------------------------

// Only while editing; watching, a click plays and pauses.
const selected = computed(() => (editor.session.editing ? editor.selectedItem.value : null))
const doc = computed(() => editor.state.timeline)

/** The selected picture, when it has room to move inside its area. */
const movable = computed(() => {
  const it = selected.value
  if (!it || (it.kind !== 'clip' && it.kind !== 'still') || !doc.value) return null
  const v = it as VisualItem
  const area = v.area || { x: 0, y: 0, w: doc.value.width, h: doc.value.height }
  const box = v.picture || v.box
  if (!box) return null
  const sx = box.w - area.w > 0.5
  const sy = box.h - area.h > 0.5
  return sx || sy ? { item: v, area, box, sx, sy } : null
})

const selectedText = computed(() => {
  const it = selected.value
  return it && it.kind === 'text' && it.image?.bbox ? it as TextItem : null
})

const textShift = reactive({ x: 0, y: 0 })
const textBox = computed(() => {
  const it = selectedText.value
  const d = doc.value
  if (!it || !d) return null
  const t = editor.state.t
  if (t < it.start || t >= it.start + it.duration) return null
  const b = it.image!.bbox!
  return {
    left: `${((b.x + textShift.x * d.width) / d.width) * 100}%`,
    top: `${((b.y + textShift.y * d.height) / d.height) * 100}%`,
    width: `${(b.w / d.width) * 100}%`,
    height: `${(b.h / d.height) * 100}%`,
  }
})

/** The words under the pointer: the selected ones first, else the topmost. */
function textAt(e: PointerEvent): TextItem | null {
  const d = doc.value
  const r = stageRef.value?.getBoundingClientRect()
  if (!editor.session.editing || !d || !r) return null
  const fx = ((e.clientX - r.left) / r.width) * d.width
  const fy = ((e.clientY - r.top) / r.height) * d.height
  const pad = 6 * (d.width / r.width)
  const t = editor.state.t
  const under = (rowsOf(d).text as TextItem[]).filter((it) => {
    const b = it.image?.bbox
    return !!b && t >= it.start && t < it.start + it.duration
      && fx >= b.x - pad && fx <= b.x + b.w + pad && fy >= b.y - pad && fy <= b.y + b.h + pad
  })
  return under.find(it => it.id === selectedText.value?.id) || under[under.length - 1] || null
}

const hoverText = ref(false)
const drag = ref(false)
const grab = computed(() => hoverText.value || (!!movable.value && !selectedText.value && inSelected.value))
const inSelected = computed(() => {
  const it = selected.value
  const t = editor.state.t
  return !!it && t >= it.start && t < it.start + it.duration
})
function onHover(e: PointerEvent) {
  if (!drag.value) hoverText.value = !editor.state.playing && !!textAt(e)
}

function onDown(e: PointerEvent) {
  if (e.button !== 0) return
  const el = stageRef.value!
  const r = el.getBoundingClientRect()
  const d = doc.value
  const scale = d ? d.width / r.width : 1
  const x0 = e.clientX
  const y0 = e.clientY
  const text = editor.state.playing ? null : textAt(e)
  const again = !!text && (text.id === selectedText.value?.id || editor.state.picked.includes(text.id))
  const pic = !text && inSelected.value ? movable.value : null
  let moved = false
  el.setPointerCapture?.(e.pointerId)
  const move = (ev: PointerEvent) => {
    const dx = ev.clientX - x0
    const dy = ev.clientY - y0
    if (!moved && Math.hypot(dx, dy) < 4) return
    if (!moved && !text && !pic) return
    if (!moved && text && !again) editor.select(text.id)
    moved = true
    drag.value = true
    if (text && d) {
      textShift.x = (dx * scale) / d.width
      textShift.y = (dy * scale) / d.height
      editor.player.value?.setTextShift(text.id, [textShift.x, textShift.y])
    } else if (pic) {
      editor.player.value?.setDragBox(pic.item.id, movedBox(pic, dx * scale, dy * scale))
    }
  }
  const up = (ev: PointerEvent) => {
    el.removeEventListener('pointermove', move)
    el.removeEventListener('pointerup', up)
    el.removeEventListener('pointercancel', up)
    drag.value = false
    if (!moved) {
      if (ev.type !== 'pointerup') return
      if (!text) editor.togglePlayback()
      else if (again && text.id === selectedText.value?.id) editor.state.typing = text.id
      else editor.select(text.id)
      return
    }
    const dx = (ev.clientX - x0) * scale
    const dy = (ev.clientY - y0) * scale
    if (text && d) {
      const b = text.image!.bbox!
      const cx = clamp((b.x + b.w / 2 + dx) / d.width, 0, 1)
      const cy = clamp((b.y + b.h / 2 + dy) / d.height, 0, 1)
      const position: [number, number] = [Math.round(cx * 1000) / 1000, Math.round(cy * 1000) / 1000]
      // Picked together, they go to the same place.
      const ids = editor.state.picked.includes(text.id) ? editor.selectedItems.value.filter(i => i.kind === 'text').map(i => i.id) : [text.id]
      editor.edit(e2 => ids.reduce((next, id) => setOverride(next, id, 'position', position), e2))
      // The outline follows the words until the new picture of them arrives.
      const stop = watch(() => selectedText.value?.image?.bbox, () => {
        textShift.x = 0
        textShift.y = 0
        editor.player.value?.setTextShift(text.id, null)
        stop()
      })
    } else if (pic) {
      const box = movedBox(pic, dx, dy)
      const frame = { ...(pic.item.ov?.frame || {}) }
      if (pic.sx) frame.x = slackPosition(box.x, pic.area.x, pic.area.w, box.w)
      if (pic.sy) frame.y = slackPosition(box.y, pic.area.y, pic.area.h, box.h)
      editor.edit(e2 => setOverride(e2, pic.item.id, 'frame', frame))
      const stop = watch(() => selected.value && (selected.value as VisualItem).box, () => {
        editor.player.value?.setDragBox(pic.item.id, null)
        stop()
      })
    }
  }
  el.addEventListener('pointermove', move)
  el.addEventListener('pointerup', up)
  el.addEventListener('pointercancel', up)
}

/** The picture's box moved by (dx, dy) output pixels, kept covering its area. */
function movedBox(pic: { area: Rect; box: Rect; sx: boolean; sy: boolean }, dx: number, dy: number): Rect {
  const { area, box } = pic
  const x = pic.sx ? clamp(box.x + dx, area.x + area.w - box.w, area.x) : box.x
  const y = pic.sy ? clamp(box.y + dy, area.y + area.h - box.h, area.y) : box.y
  return { ...box, x, y }
}

/** Where a box sits in its slack: -1 at the area's start edge, 1 at its end edge, 0 centered. */
function slackPosition(pos: number, areaPos: number, areaLen: number, boxLen: number): number {
  const slack = areaLen - boxLen
  if (Math.abs(slack) < 1e-6) return 0
  return Math.round(clamp((2 * (pos - areaPos)) / slack - 1, -1, 1) * 1000) / 1000
}
</script>
