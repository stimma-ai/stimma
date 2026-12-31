import { createApp, h, reactive, nextTick } from 'vue'
import StackSelectCanvas from '../../src/imageEditor/components/StackSelectCanvas.vue'
import { useSelection } from '../../src/imageEditor/ported/useSelection'

// Usually a photo shown smaller than its pixels, the way the editor fits one.
const { sourceScale } = window as unknown as { sourceScale: number }
const source = document.createElement('canvas')
source.width = 600 * sourceScale
source.height = 400 * sourceScale
const model = useSelection()
const state = reactive({ combine: 'add', featherPx: 0, brushSize: 60 })
const captures: HTMLCanvasElement[] = []
createApp({ setup: () => () => h(StackSelectCanvas, {
  source, model, displayWidth: 600, displayHeight: 400, armed: 'brush', ...state,
  onGestureCapture: ({ coverage }: { coverage: HTMLCanvasElement }) => captures.push(coverage),
}) }).mount('#app')
Object.assign(window, { brushTest: { state, model, captures, nextTick } })
