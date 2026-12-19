import { createApp, h, ref } from 'vue'
import ArtifactStage from '../../src/components/chat/ArtifactStage.vue'
import ProductionRefTray from '../../src/production/ProductionRefTray.vue'
import { loadProductionsPreference } from '../../src/production/useExperimentalProductions'
import { useFlowReferences, formatReferencesForMessage } from '../../src/composables/useFlowReferences'
import { useMarkers } from '../../src/composables/useMarkers'
import '../../src/style.css'

// The chat's split view showing a video built from clips, inside a box whose
// width the test changes. Refer in chat goes where ChatView sends it.
const width = ref(1100)
const height = ref(700)
const referred: unknown[] = []
const saved: unknown[] = []
const revision = {
  id: 1, media_id: 100, media_hash: 'hash-100', file_format: 'mp4', revision_number: 1, width: 320, height: 180,
  sidecars: [{ format: 'production.source', status: 'available' }],
}
const refs = useFlowReferences(1)
;(window as any).stage = { width, height, referred, saved, message: () => formatReferencesForMessage(refs.items.value) }
useMarkers().init()
void loadProductionsPreference().then(() => createApp({
  setup: () => () => h('div', { style: `display: flex; flex-direction: column; height: ${height.value}px; width: ${width.value}px` }, [
    h('div', { style: 'flex: none' }, [h(ProductionRefTray, { chatId: 1 })]),
    h('div', { style: 'display: flex; flex: 1; min-height: 0' }, [
      h(ArtifactStage, {
        active: true, chatId: 1, projectId: null,
        asset: { id: 1, title: 'Night market', current_revision_id: 1 }, revisions: [revision],
        viewedRevision: revision, viewedRevisionId: 1, latestRevisionId: 1, onNewest: true, loading: false,
        onReferItem: (r: any) => { referred.push(r); refs.add(r) },
        onControlsSaved: (r: unknown) => saved.push(r),
      }),
    ]),
  ]),
}).mount('#app'))
