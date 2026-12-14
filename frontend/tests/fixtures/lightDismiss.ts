import { createApp, defineComponent, h, KeepAlive, ref, Teleport } from 'vue'
import ActionMenu from '../../src/components/ActionMenu.vue'
import { useLightDismiss } from '../../src/composables/useLightDismiss'
import '../../src/style.css'

const tileClicks = ref(0)
const canvasPresses = ref(0)
const toastClicks = ref(0)
const picked = ref<string[]>([])

// A submenu teleported out of its parent menu, with its own dismissal.
const Submenu = defineComponent({
  props: { parent: { type: Object, default: null } },
  emits: ['close'],
  setup(props, { emit }) {
    const el = ref<HTMLElement | null>(null)
    useLightDismiss({
      isOpen: () => true,
      inside: () => [el.value],
      parent: () => props.parent as HTMLElement | null,
      close: () => emit('close'),
    })
    return () => h(Teleport, { to: 'body' }, h('div', { ref: el, role: 'menu', 'aria-label': 'Submenu' },
      h('button', { onClick: () => picked.value.push('sub') }, 'Sub item')))
  },
})

// A dropdown with a trigger that toggles it and a picker teleported out of it.
const Dropdown = defineComponent({
  props: { name: { type: String, required: true } },
  setup(props) {
    const open = ref(false)
    const sub = ref(false)
    const root = ref<HTMLElement | null>(null)
    const menu = ref<HTMLElement | null>(null)
    useLightDismiss({
      isOpen: () => open.value,
      inside: () => [root.value],
      insideSelector: `[data-picker="${props.name}"]`,
      close: () => { open.value = false; sub.value = false },
    })
    return () => h('div', { ref: root, style: 'display:inline-block;margin:8px' }, [
      h('button', { onClick: () => { open.value = !open.value } }, props.name),
      open.value ? h('div', { ref: menu, role: 'menu', 'aria-label': props.name }, [
        h('button', { onClick: () => picked.value.push(props.name) }, `${props.name} item`),
        h('button', { onClick: () => { sub.value = true } }, `${props.name} more`),
      ]) : null,
      sub.value ? h(Submenu, { parent: menu.value, onClose: () => { sub.value = false } }) : null,
      open.value ? h(Teleport, { to: 'body' }, h('div', { 'data-picker': props.name },
        h('button', { onClick: () => picked.value.push(`${props.name} picker`) }, `${props.name} picker`))) : null,
    ])
  },
})

const actionMenu = ref(false)
const cachedTab = ref(true)
const OtherTab = defineComponent({ render: () => h('div', 'Other tab') })
Object.assign(window, { lightDismiss: {
  tileClicks: () => tileClicks.value,
  canvasPresses: () => canvasPresses.value,
  toastClicks: () => toastClicks.value,
  picked: () => picked.value.slice(),
  openActionMenu: () => { actionMenu.value = true },
  actionMenuOpen: () => actionMenu.value,
  switchTab: () => { cachedTab.value = !cachedTab.value },
} })

createApp({ render: () => h('div', [
  h(Dropdown, { name: 'First' }),
  h(Dropdown, { name: 'Second' }),
  // A cached tab, like the app's KeepAlive views.
  h(KeepAlive, null, [cachedTab.value ? h(Dropdown, { key: 'cached', name: 'Cached' }) : h(OtherTab, { key: 'other' })]),
  // Grid tiles stop their clicks, which hid them from bubble-phase listeners.
  h('div', { 'data-tile': '', style: 'width:200px;height:120px;margin:200px 8px 8px;background:#888',
    onClick: (event: MouseEvent) => { event.stopPropagation(); tileClicks.value++ } }, 'Tile'),
  // A canvas starts its stroke on pointerdown.
  h('div', { 'data-canvas': '', style: 'width:200px;height:80px;margin:8px;background:#444',
    onPointerdown: () => { canvasPresses.value++ } }, 'Canvas'),
  h('input', { 'aria-label': 'Search' }),
  h('div', { 'data-toast-stack': '', style: 'position:fixed;right:8px;bottom:8px' },
    h('button', { onClick: () => { toastClicks.value++ } }, 'Undo')),
  h(ActionMenu, { visible: actionMenu.value, x: 400, y: 20,
    actions: [{ id: 'rename', label: 'Rename' }],
    onClose: () => { actionMenu.value = false } }),
]) }).mount('#app')
