import { createApp, h, ref } from 'vue'
import ArtifactStage from '../../src/components/chat/ArtifactStage.vue'
import ProductionRefTray from '../../src/production/ProductionRefTray.vue'
import { loadProductionsPreference } from '../../src/production/useExperimentalProductions'
import { useFlowReferences, formatReferencesForMessage } from '../../src/composables/useFlowReferences'
import { useMarkers } from '../../src/composables/useMarkers'
import { useToasts } from '../../src/composables/useToasts'
import '../../src/style.css'

// The chat's split view showing a video built from clips, inside a box whose
// width the test changes. Refer in chat goes where ChatView sends it; a saved
// version becomes the viewed one, as in the chat. `remount` builds the stage
// again, as the chat view does across a width breakpoint.
const width = ref(1100)
const height = ref(700)
const generation = ref(0)
// The video shown: the tests' own, or one a server really has.
const given = (window as any).video ?? { asset: 1, chat: 1, versions: [[1, 100]] }
const assetId = ref(given.asset)
const referred: unknown[] = []
const saved: unknown[] = []
const showAfter = ref(80)
const revision = (id: number, mediaId: number) => ({
  id, media_id: mediaId, media_hash: `hash-${mediaId}`, file_format: 'mp4', revision_number: id, width: 320, height: 180,
  sidecars: [{ format: 'production.source', status: 'available' }],
})
const revisions = ref(given.versions.map(([id, media]: [number, number]) => revision(id, media)))
const viewed = ref(revisions.value.at(-1)!)
const refs = useFlowReferences(given.chat)
;(window as any).stage = {
  width, height, referred, saved, showAfter,
  shown: () => viewed.value.media_id,
  toasts: () => useToasts().toasts.value.map((t: any) => t.message),
  message: () => formatReferencesForMessage(refs.items.value),
  remount: () => { generation.value++ },
  // A version comes into view by itself: the chat heard of it before the editor did.
  show: (id: number, mediaId: number) => { revisions.value = [...revisions.value, revision(id, mediaId)]; viewed.value = revisions.value.at(-1)! },
  // One more there is, and one picked from the versions.
  know: (id: number, mediaId: number) => { revisions.value = [...revisions.value, revision(id, mediaId)] },
  pick: (mediaId: number) => { viewed.value = revisions.value.find(r => r.media_id === mediaId)! },
}
useMarkers().init()
void loadProductionsPreference().then(() => createApp({
  setup: () => () => h('div', { style: `display: flex; flex-direction: column; height: ${height.value}px; width: ${width.value}px` }, [
    h('div', { style: 'flex: none' }, [h(ProductionRefTray, { chatId: given.chat })]),
    h('div', { style: 'display: flex; flex: 1; min-height: 0' }, [
      h(ArtifactStage, {
        key: generation.value,
        active: true, chatId: given.chat, projectId: null,
        asset: { id: assetId.value, title: 'Night market', current_revision_id: viewed.value.id }, revisions: revisions.value,
        viewedRevision: viewed.value, viewedRevisionId: viewed.value.id, latestRevisionId: viewed.value.id, onNewest: true, loading: false,
        onReferItem: (r: any) => { referred.push(r); refs.add(r) },
        onControlsSaved: (r: any) => {
          saved.push(r)
          const next = revision(r.revision_id, r.media_id)
          // The chat fetches the version before it shows it.
          setTimeout(() => {
            assetId.value = r.asset_id
            revisions.value = [...revisions.value.filter(x => x.media_id !== next.media_id), next]
            viewed.value = next
          }, showAfter.value)
        },
      }),
    ]),
  ]),
}).mount('#app'))
