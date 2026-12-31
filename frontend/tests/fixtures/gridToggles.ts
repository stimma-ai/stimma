import { createApp, h, ref } from 'vue'
import GridViewer from '../../src/components/viewers/GridViewer.vue'
import '../../src/style.css'

const open = ref(true)
const selected = ref<any>(null)
const comparing = ref(false)
const picked = ref<any[]>([])
Object.assign(window, { gridTest: {
  open: (value: boolean) => { open.value = value },
  compare: () => { comparing.value = true },
  picked: () => picked.value.map(cell => cell.mediaId),
  selected: () => selected.value && {
    row: selected.value.row, col: selected.value.col, id: selected.value.cell.resolved.id,
    rows: selected.value.gridData.rows, cols: selected.value.gridData.cols,
    member: selected.value.gridData.cells.includes(selected.value.cell),
    ids: selected.value.gridData.cells.map((cell: any) => cell.resolved.id),
  },
} })
createApp({ render: () => h('div', { style: 'width:100vw;height:100vh' }, open.value
  ? [h(GridViewer, { mediaId: Number(new URLSearchParams(location.search).get('grid')), inPanel: true, multiSelectMode: comparing.value, onSelectionChange: (cells: any[]) => { picked.value = cells }, onSelectCell: (e: any) => { selected.value = e } })]
  : []) }).mount('#app')
