import { createApp, h } from 'vue'
import ContactSheetViewer from '../../src/components/sheets/ContactSheetViewer.vue'
import '../../src/style.css'

createApp({ render: () => h('div', { style: 'height: 1000px' }, [h(ContactSheetViewer, { mediaId: 50, readonly: true })]) }).mount('#app')
