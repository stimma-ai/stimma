import { createApp, defineComponent, h, ref, type FunctionalComponent } from 'vue'
import '../../src/style.css'
import ProvenanceSteps from '../../src/provenance/ProvenanceSteps.vue'
import { provideProvenanceHost } from '../../src/provenance/host'
import { viewFromProvenance } from '../../src/provenance/fromProvenance'
import { buildProvenance } from '../../src/utils/mediaProvenance'

// Histories as the backend sends them, through the app's own model. Opened
// pictures land in window.opened; a thumbnail shows its media id.
const opened: number[] = ((window as any).opened = [])
const step = (media_id: number, prompt: string, inputs: [number, string][] = [], extra = {}) => ({
  media_id, task_type: inputs.length ? 'image-to-video' : 'text-to-image', tool_id: inputs.length ? 'x:Motion' : 'x:Paint', prompt,
  parameters: { seed: media_id * 11, steps: 28 }, source_inputs: inputs.map(([id, role]) => ({ media_id: id, role })), generated_at: '2026-10-12T10:00:00Z', ...extra,
})
const item = ({ media_id, ...meta }: any, ...lineage_trace: unknown[]) => ({ id: media_id, generation_metadata: { ...meta, lineage_trace } })

const CASES: Record<string, any> = {
  line: item(step(3, 'pan left', [[2, 'start_image']]), step(1, 'a harbor'), step(2, 'warmer', [[1, 'input_image']])),
  frames: item(step(30, 'day to night', [[10, 'start_image'], [20, 'end_image']]), step(10, 'a harbor by day'), step(20, 'a harbor at night', [], { inspired_by: { media_id: 7 } })),
  clips: item(step(50, 'joined', [[30, 'input_video'], [40, 'input_video'], [60, 'input_video']]),
    step(10, 'a harbor by day'), step(20, 'a harbor at night'), step(30, 'day to night', [[10, 'start_image'], [20, 'end_image']]), step(40, 'waves', [[10, 'start_image']]), step(60, 'a gull')),
}

const Thumb: FunctionalComponent<{ thumbRef: any }> = p => h('div', { class: 'w-full h-full bg-surface-raised text-xs', 'data-media': p.thumbRef?.mediaId }, p.thumbRef?.mediaId)
Thumb.props = ['thumbRef', 'fallbackRef', 'alt', 'size', 'cover']
const current = ref('line')

const Host = defineComponent({
  setup() {
    provideProvenanceHost({
      thumbnail: Thumb,
      openInput: (input: any) => { opened.push(input.origin.mediaId) },
      inputActions: () => [{ label: 'View', run() {} }, { label: 'Compare', run() {} }],
    })
    return () => h('div', { class: 'p-4 bg-surface-elevated', 'data-panel': '' }, h(ProvenanceSteps, { steps: viewFromProvenance(buildProvenance(CASES[current.value])).steps }, {
      actions: ({ step }: any) => h('button', { class: 'w-7 h-7', 'data-use': step.id }, '↻'),
    }))
  },
})
;(window as any).show = (name: string) => { current.value = name }
document.getElementById('app')!.style.width = '384px'
createApp(Host).mount('#app')
