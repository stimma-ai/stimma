import { createApp, h, ref } from 'vue'
import ContactSheetViewer from '../../src/components/sheets/ContactSheetViewer.vue'
import { SHEET_SLIDESHOW } from '../../src/components/sheets/useContactSheet'
import { makeProfileKey } from '../../src/utils/storageKeys'
import { syncedStorage } from '../../src/utils/workspaceStore'
import '../../src/style.css'

// Picture 1 was seen on an earlier visit; 2 and 3 are new.
syncedStorage.setItem(makeProfileKey('contact-sheet', 77, 'seen'), JSON.stringify({ media: [1] }))

const visit = ref(0)
const revision = ref(50)
const opened: number[] = []
createApp({
  // ChatView's slideshow marks the opened picture seen; this stands in for it.
  provide: { [SHEET_SLIDESHOW as symbol]: ({ list, index, sheet }: any) => { opened.push(list[index].mediaId); sheet.markSeen([list[index].mediaId]) } },
  render: () => h('div', { style: 'height: 1000px' }, visit.value % 2 ? [] : [h(ContactSheetViewer, { key: visit.value, mediaId: revision.value })]),
}).mount('#app')
;(window as any).sheetTest = { leave: () => { visit.value++ }, back: () => { visit.value++ }, revise: () => { revision.value = 51 }, opened }
