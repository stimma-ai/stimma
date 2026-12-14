import { createApp, defineComponent, h, ref, Teleport } from 'vue'
import ActionMenu from '../../src/components/ActionMenu.vue'
import { useLightDismiss } from '../../src/composables/useLightDismiss'
import '../../src/style.css'

const tileClicks = ref(0)
const picked = ref<string[]>([])

// A dropdown with a trigger that toggles it and a picker teleported out of it.
const Dropdown = defineComponent({
  props: { name: { type: String, required: true } },
  setup(props) {
    const open = ref(false)
    const root = ref<HTMLElement | null>(null)
    useLightDismiss({
      isOpen: () => open.value,
      inside: () => [root.value],
      insideSelector: `[data-picker="${props.name}"]`,
      close: () => { open.value = false },
    })
    return () => h('div', { ref: root, style: 'display:inline-block;margin:8px' }, [
      h('button', { onClick: () => { open.value = !open.value } }, props.name),
      open.value ? h('div', { role: 'menu', 'aria-label': props.name }, [
        h('button', { onClick: () => picked.value.push(props.name) }, `${props.name} item`),
      ]) : null,
      open.value ? h(Teleport, { to: 'body' }, h('div', { 'data-picker': props.name },
        h('button', { onClick: () => picked.value.push(`${props.name} picker`) }, `${props.name} picker`))) : null,
    ])
  },
})

const actionMenu = ref(false)
Object.assign(window, { lightDismiss: {
  tileClicks: () => tileClicks.value,
  picked: () => picked.value.slice(),
  openActionMenu: () => { actionMenu.value = true },
  actionMenuOpen: () => actionMenu.value,
} })

createApp({ render: () => h('div', [
  h(Dropdown, { name: 'First' }),
  h(Dropdown, { name: 'Second' }),
  // Grid tiles stop their clicks, which hid them from bubble-phase listeners.
  h('div', { 'data-tile': '', style: 'width:200px;height:120px;margin:200px 8px 8px;background:#888',
    onClick: (event: MouseEvent) => { event.stopPropagation(); tileClicks.value++ } }, 'Tile'),
  h(ActionMenu, { visible: actionMenu.value, x: 400, y: 20,
    actions: [{ id: 'rename', label: 'Rename' }],
    onClose: () => { actionMenu.value = false } }),
]) }).mount('#app')
