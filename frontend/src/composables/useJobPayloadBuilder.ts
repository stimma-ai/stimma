/**
 * Schema-driven job payload builder for ToolView.
 *
 * Extracts parameters from the tool's unified parameter_schema rather than
 * hardcoded task-type branches.
 */

import axios from 'axios'
import { toWire as keyframesToWire, lineageIds as keyframeLineageIds } from '../utils/keyframes.ts'
import { detectResolutionControls } from '../utils/resolutionControls.ts'
import { envelopeFromSchema, nearestAllowed, planJob, SIZING_PARAM, type Pair } from '../utils/sizing.ts'

const API_BASE = '/api'

// Types
export interface PayloadBuilderState {
  globalPrefs: {
    prompt: string
    negative_prompt: string
    folder_path: string
    inputImages: Array<{ path: string; mediaId?: number; width?: number; height?: number; _originalPath?: string; _originalHash?: string; _preprocessor?: string | null; _flip?: any; _videoSource?: { mediaId?: number } | null }>
    // Inpaint tools: extra reference images appended after inputImages in the
    // input_images payload (target first, refs after). Empty on other tools.
    inpaintRefImages?: Array<{ path: string; mediaId?: number }>
    inputVideos: Array<{ path: string; mediaId?: number }>
    inputAudios: Array<{ path: string; mediaId?: number }>
    promptOptions?: any
    autoMarkerIds?: number[]
  }
  modelParams: Record<string, any>
  videoImages: {
    startImage: { path: string; mediaId?: number; _videoSource?: { mediaId?: number } | null } | null
    endImage: { path: string; mediaId?: number; _videoSource?: { mediaId?: number } | null } | null
  }
  maskDataUrl: string | null
  /** The attached elements' checked images, sent after the user's own (useToolElements). */
  elementImages?: Array<{ path: string; mediaId?: number; width?: number; height?: number }>
  enabledLoras: any[]
  inputImageWidth: number
  inputImageHeight: number
  finalResolution?: number
  /** The first input image is the frame (the edit base): the output size follows its shape. */
  sizeFrame?: boolean
}

export interface PayloadBuilderConfig {
  tool: {
    generator: string
    model: string
    task_type: string
    task_types?: string[]  // All supported task types (tool may support multiple)
    full_tool_id: string
    parameter_schema?: { properties?: Record<string, any>; required?: string[] }
  }
  generatorInstanceId: string
  autoDeleteDuration: number
  projectId?: number | null  // Project scope for associating generated media
}

export interface PreUploadResult {
  [key: string]: any
}

// A picked item's own mediaId if it's a real library image, else the library
// id of the video it was frame-grabbed from (for lineage) — an extracted
// frame isn't itself a library item, so its only linkable identity is its
// source video's id, stashed on `_videoSource` by MediaPicker/ToolView.
/** The library id a picked input stands for: its own, or the video a frame was grabbed
    from. Tool View's prompt preparation uses the same lookup, so its key matches a run's. */
export function lineageMediaId(i: { mediaId?: number; _videoSource?: { mediaId?: number } | null }): number | undefined {
  return i.mediaId ?? i._videoSource?.mediaId ?? undefined
}

// All picked images in payload order: the primary input slot first, then any
// inpaint reference images (target = input_images[0], refs after), then the attached
// elements' checked images, so "image 1" is always the user's own first image.
function allPickedImages(s: Pick<PayloadBuilderState, 'globalPrefs' | 'elementImages'>) {
  return [...s.globalPrefs.inputImages, ...(s.globalPrefs.inpaintRefImages ?? []), ...(s.elementImages ?? [])]
}

function usesVideoFramePicker(config: PayloadBuilderConfig): boolean {
  return config.tool.parameter_schema?.properties?.input_images?.['x-control'] === 'video_frame_picker'
}

function activePickedImages(config: PayloadBuilderConfig, state: PayloadBuilderState) {
  if (!usesVideoFramePicker(config)) return allPickedImages(state)
  return [state.videoImages.startImage, state.videoImages.endImage].filter(Boolean) as Array<{
    path: string
    mediaId?: number
    _videoSource?: { mediaId?: number } | null
  }>
}

/**
 * Media lineage must remain positional with input_images. An editor composite
 * is uploaded for the first slot and has no library id; filtering that null
 * would incorrectly make reference 1 look like the edited target.
 */
export function positionalImageMediaIds(s: PayloadBuilderState): (number | null)[] {
  const ids = allPickedImages(s).map(i => lineageMediaId(i) ?? null)
  return ids.some(id => id != null) ? ids : []
}

// Parameter extractors - keyed by parameter_schema property name.
// Unified table: well-known inputs (prompt, images, mask, dimensions, seed) and
// tuning parameters (steps, cfg, sampler, etc.) all live here, keyed by field name.
const paramExtractors: Record<string, (s: PayloadBuilderState) => any> = {
  // Text inputs
  'prompt': (s) => s.globalPrefs.prompt || '',
  'negative_prompt': (s) => s.globalPrefs.negative_prompt || '',

  // Image inputs (unified array)
  'input_images': (s) => {
    return allPickedImages(s).map(i => i.path)
  },
  'input_media_ids': (s) => positionalImageMediaIds(s),

  // Video inputs (unified array)
  'input_videos': (s) => s.globalPrefs.inputVideos.map(v => v.path),
  'input_video_media_ids': (s) => s.globalPrefs.inputVideos.map(v => v.mediaId).filter(Boolean),

  // Audio inputs (unified array) — audio-conditioned tools (lip-sync, avatar)
  'input_audios': (s) => s.globalPrefs.inputAudios.map(a => a.path),
  'input_audio_media_ids': (s) => s.globalPrefs.inputAudios.map(a => a.mediaId).filter(Boolean),

  // Mask is handled by pre-upload, not extracted here
  'mask': () => null,

  // Resolution/dimension params
  'width': (s) => s.modelParams.width,
  'height': (s) => s.modelParams.height,
  'megapixels': (s) => s.modelParams.megapixels,
  // Upscale resolution - always send finalResolution (computed from either mode)
  'resolution': (s) => s.finalResolution,
  // scale_factor is UI-only; always send resolution instead
  'scale_factor': () => undefined,
  'aspect_ratio': (s) => s.modelParams.aspect_ratio,
  'image_size': (s) => s.modelParams.image_size,

  // Sampling params
  'cfg': (s) => s.modelParams.cfg,
  'guidance': (s) => s.modelParams.guidance,
  'steps': (s) => s.modelParams.steps,
  'denoise': (s) => s.modelParams.denoise,
  'shift': (s) => s.modelParams.shift,
  'sampler': (s) => s.modelParams.sampler,
  'scheduler': (s) => s.modelParams.scheduler,
  'seed': (s) => s.modelParams.seed,
  'temperature': (s) => s.modelParams.temperature,

  // Model selection
  'checkpoint': (s) => s.modelParams.checkpoint,
  'loras': (s) => s.enabledLoras,
  'selected_loras': (s) => s.enabledLoras,

  // Video params
  'frame_count': (s) => s.modelParams.frameCount,
  'fps': (s) => s.modelParams.fps,
  'duration': (s) => s.modelParams.duration,

  // Upscale params
  'color_correction': (s) => s.modelParams.colorCorrection || 'lab',

  // Inpaint/outpaint params
  'strength': (s) => s.modelParams.strength,
  'context_expand_factor': (s) => s.modelParams.context_expand_factor,
  'mask_blend_pixels': (s) => s.modelParams.mask_blend_pixels,
  'mask_fill_holes': (s) => s.modelParams.mask_fill_holes,
  'feathering': (s) => s.modelParams.feathering,

  // Outpaint growth (expand_*_pct) needs no entry here — the generic
  // modelParams fallback below carries it. The bare top/bottom/left/right
  // extractors that used to sit here were an older outpaint convention that no
  // tool declares; each one only re-read modelParams under its own name, so the
  // fallback already did exactly the same thing.
}

/**
 * Determine the effective task type based on tool capabilities and current state.
 *
 * For tools that support multiple task types (e.g., both "text-to-image" and "image-to-image"),
 * we infer the task type based on what inputs are provided:
 * - If input images are provided AND tool supports "image-to-image" → "image-to-image"
 * - If start frame is provided AND tool supports "image-to-video" → "image-to-video"
 * - If input videos are provided AND tool supports "video-to-video" → "video-to-video"
 * - Otherwise → use the primary task_type
 *
 * This ensures lineage tracking and source_inputs are properly recorded.
 */
export function resolveEffectiveTaskType(config: PayloadBuilderConfig, state: PayloadBuilderState): string {
  const taskTypes = config.tool.task_types || [config.tool.task_type]
  const primaryTaskType = config.tool.task_type

  // Check if input images are provided
  const hasInputImages = [...state.globalPrefs.inputImages, ...(state.elementImages ?? [])].some(img => img.path)
  const hasInputVideos = state.globalPrefs.inputVideos.length > 0 &&
    state.globalPrefs.inputVideos.some(video => video.path)

  // If tool supports image-to-image and we have input images, use image-to-image
  if (hasInputImages && taskTypes.includes('image-to-image')) {
    return 'image-to-image'
  }

  // If tool supports image-to-video and we have a start frame, use image-to-video
  if (taskTypes.includes('image-to-video') && primaryTaskType === 'text-to-video') {
    if (usesVideoFramePicker(config) && state.videoImages?.startImage?.path) {
      return 'image-to-video'
    }
  }

  if (hasInputVideos && taskTypes.includes('video-to-video')) {
    return 'video-to-video'
  }

  return primaryTaskType
}

/**
 * Build the base payload common to all job types
 */
export function buildBasePayload(config: PayloadBuilderConfig, state: PayloadBuilderState) {
  return {
    tool_id: config.tool.full_tool_id,
    task_type: resolveEffectiveTaskType(config, state),
    folder_path: state.globalPrefs.folder_path,
    generator_instance_id: config.generatorInstanceId,
    auto_delete_duration: config.autoDeleteDuration,
    auto_marker_ids: state.globalPrefs.autoMarkerIds?.length ? [...state.globalPrefs.autoMarkerIds] : undefined,
    project_id: config.projectId || undefined,
  }
}

/**
 * Extract parameter values from state based on what's defined in parameter_schema.
 * The unified bucket: well-known inputs (prompt, images, mask, dimensions, seed)
 * and tuning parameters (steps, cfg, sampler, etc.) all live in parameter_schema.
 */
export function extractParameters(config: PayloadBuilderConfig, state: PayloadBuilderState): Record<string, any> {
  const props = config.tool.parameter_schema?.properties || {}
  const params: Record<string, any> = {}

  for (const fieldName of Object.keys(props)) {
    if (fieldName === 'input_images' && usesVideoFramePicker(config)) {
      params.input_images = activePickedImages(config, state).map(image => image.path)
      continue
    }
    if (props[fieldName]?.['x-control'] === 'keyframes') {
      // Display items → the schema's {media, at, from, length, sound}; library
      // ids ride along positionally for lineage (stripped before the provider).
      const items = state.modelParams[fieldName]
      if (Array.isArray(items) && items.length) {
        const timeline = props[fieldName]['x-timeline'] || {}
        const duration = Number(state.modelParams[timeline.duration || 'duration']) || 0
        params[fieldName] = keyframesToWire(items, duration)
        const ids = keyframeLineageIds(items, duration)
        if (ids.some(id => id != null)) params[`${fieldName}_media_ids`] = ids
      }
      continue
    }
    const extractor = paramExtractors[fieldName]
    if (extractor) {
      const value = extractor(state)
      if (value !== null && value !== undefined) {
        params[fieldName] = value
      }
    } else {
      // Fallback: try to get directly from modelParams (for generic params)
      const value = state.modelParams[fieldName]
      if (value !== undefined) {
        params[fieldName] = value
      }
    }
  }

  // An Element supplies a reference, never an implicit edit target. Keep a
  // manually picked target first and honor the switch for that case.
  if ('references_only' in props && state.elementImages?.length && !state.globalPrefs.inputImages.some(i => i.path)) {
    params.references_only = true
  }

  // Fixed-size and envelope tools: send the target the user picked (unsnapped)
  // and whether the first input image is the frame. The backend queue plans
  // the native request from these (trim/pad the frame, crop the output) and
  // strips them before the provider call. width/height carry a legal size so
  // the request is valid even before planning. Video snaps to the nearest pair.
  const allowedDims = detectResolutionControls(props).allowedDimensions
  const envelope = envelopeFromSchema(props)
  if ((allowedDims || envelope) && params.width && params.height) {
    const target: Pair = [Math.round(Number(params.width)), Math.round(Number(params.height))]
    if (resolveEffectiveTaskType(config, state).includes('video')) {
      if (allowedDims) [params.width, params.height] = nearestAllowed(allowedDims, target[0], target[1])
    } else {
      const first = activePickedImages(config, state)[0] as { path?: string; width?: number; height?: number } | undefined
      const frame = !params.references_only && !!state.sizeFrame && !!first?.path
      const frameDims: Pair | null = frame && first!.width && first!.height ? [first!.width, first!.height] : null
      const plan = planJob(target, frameDims, allowedDims, envelope)
      if (plan) [params.width, params.height] = plan.request
      params[SIZING_PARAM] = { target, frame }
    }
  }

  // Add media IDs for image inputs (lineage). A frame grabbed from a library
  // video has no mediaId of its own — lineageMediaId() falls back to the
  // source video's id (stashed on _videoSource) so the generated output still
  // links back to it.
  if ('input_images' in props) {
    if (usesVideoFramePicker(config) && state.videoImages.startImage) {
      // VideoFramePicker mode — media IDs from videoImages, positional with
      // input_images (start, end); pad with null so a missing id doesn't
      // shift the other slot's id into the wrong role.
      const startId = lineageMediaId(state.videoImages.startImage) ?? null
      let ids: (number | null)[] | null = null
      if (!state.videoImages.endImage) {
        if (startId != null) ids = [startId]
      } else {
        const endId = lineageMediaId(state.videoImages.endImage) ?? null
        if (startId != null || endId != null) ids = [startId, endId]
      }
      if (ids) params.input_media_ids = ids
    } else if (positionalImageMediaIds(state).length > 0) {
      // ImagePicker mode — media IDs from inputImages (+ inpaint refs)
      params.input_media_ids = positionalImageMediaIds(state)
    }
  }

  // Provider schemas describe only the file-path input. Media IDs are
  // Stimma-internal lineage/lifecycle metadata, so input_video_media_ids is
  // normally absent from the schema and cannot rely on the extractor loop
  // above. Keep the array positional so a missing identity cannot make a
  // later video's ID attach to the wrong path.
  if ('input_videos' in props) {
    const videoMediaIds = state.globalPrefs.inputVideos.map(v => v.mediaId ?? null)
    if (videoMediaIds.some(id => id != null)) {
      params.input_video_media_ids = videoMediaIds
    }
  }

  // Add media IDs for audio inputs (lineage) — audio-conditioned tools
  if ('input_audios' in props && state.globalPrefs.inputAudios.some(a => a.mediaId)) {
    params.input_audio_media_ids = state.globalPrefs.inputAudios.map(a => a.mediaId).filter(Boolean)
  }

  // Reference image prep: send original paths + all preprocessing metadata for
  // lineage. Positional over the full input_images payload (target + refs).
  const images = activePickedImages(config, state)
  const hasPrep = images.some((i: any) => i._preprocessor || i._paintLayerPath || i._extendPadding || i._scale || i._flip || i._crop)
  if (hasPrep) {
    params._original_input_paths = images.map((i: any) => i._originalPath || i.path)
    params._original_input_hashes = images.map((i: any) => i._originalHash).filter(Boolean)
    params._input_preprocessors = images.map((i: any) => i._preprocessor || null)
    params._input_preprocessor_params = images.map((i: any) => i._preprocessorParams || null)
    params._input_paint_layers = images.map((i: any) => i._paintLayerPath || null)
    params._input_extend_padding = images.map((i: any) => i._extendPadding || null)
    params._input_extend_bg_colors = images.map((i: any) => i._extendBgColor || null)
    params._input_scales = images.map((i: any) => i._scale || null)
    params._input_flips = images.map((i: any) => i._flip || null)
    params._input_crops = images.map((i: any) => i._crop || null)
  }

  return params
}

/**
 * Get pre-upload tasks (e.g., mask upload for inpaint)
 */
export function getPreUploadTasks(
  config: PayloadBuilderConfig,
  state: Pick<PayloadBuilderState, 'globalPrefs' | 'maskDataUrl' | 'elementImages'>
): Array<() => Promise<PreUploadResult>> {
  const tasks: Array<() => Promise<PreUploadResult>> = []
  const props = config.tool.parameter_schema?.properties || {}

  // Mask upload for inpaint
  const hasMaskInSchema = 'mask' in props
  const hasMaskDataUrl = !!state.maskDataUrl

  if (!hasMaskInSchema && hasMaskDataUrl) {
    console.warn('[PayloadBuilder] maskDataUrl exists but "mask" not in parameter_schema.properties!', {
      parameterSchemaProps: Object.keys(props),
      maskDataUrlLength: state.maskDataUrl?.length
    })
  }

  if (hasMaskInSchema && hasMaskDataUrl) {
    console.log('[PayloadBuilder] Pre-uploading mask...')
    tasks.push(async () => {
      const maskBlob = await fetch(state.maskDataUrl!).then(r => r.blob())
      const formData = new FormData()
      formData.append('file', maskBlob, 'mask.png')
      const response = await axios.post(`${API_BASE}/generate/upload-mask`, formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      })
      console.log('[PayloadBuilder] Mask uploaded, path:', response.data.path)
      return { mask: response.data.path }
    })
  }

  // Source-video metadata for tools that declare it (e.g. Topaz video tools
  // size their output from input_width/input_height/input_fps/duration).
  // Cloud-side param validation rejects undeclared keys, so only merge the
  // fields present in this tool's schema.
  const videoMetaKeys = ['input_width', 'input_height', 'input_fps', 'duration']
    .filter(k => k in props)
  const firstVideoPath = state.globalPrefs.inputVideos[0]?.path
  if (videoMetaKeys.length > 0 && 'input_videos' in props && firstVideoPath) {
    tasks.push(async () => {
      try {
        const { data } = await axios.get(`${API_BASE}/generate/video-info`, {
          params: { source_path: firstVideoPath },
        })
        const meta: Record<string, number> = {}
        if (data.width > 0) meta.input_width = data.width
        if (data.height > 0) meta.input_height = data.height
        if (data.fps > 0) meta.input_fps = data.fps
        if (data.duration > 0) meta.duration = data.duration
        return Object.fromEntries(Object.entries(meta).filter(([k]) => videoMetaKeys.includes(k)))
      } catch {
        return {} // provider falls back to its own estimates
      }
    })
  }

  // Upload paint layers for reference images that have been painted
  const images = allPickedImages(state)
  for (let i = 0; i < images.length; i++) {
    const img = images[i] as any
    if (img._paintLayerDataUrl && !img._paintLayerPath) {
      const index = i
      tasks.push(async () => {
        const paintBlob = await fetch(img._paintLayerDataUrl).then(r => r.blob())
        const formData = new FormData()
        formData.append('file', paintBlob, 'paint_layer.png')
        const response = await axios.post(`${API_BASE}/generate/upload-paint-layer`, formData, {
          headers: { 'Content-Type': 'multipart/form-data' }
        })
        // Store the uploaded path back on the image item for lineage
        images[index]._paintLayerPath = response.data.path
        return {}  // No payload merge needed — path is on the image item
      })
    }
  }

  return tasks
}

/**
 * Compute derived fields that require calculation.
 * Note: tool-specific transformations (e.g., outpaint padding → dimensions) should
 * be handled server-side by the provider, not here.
 */
export function computeDerivedFields(config: PayloadBuilderConfig, state: PayloadBuilderState): Record<string, any> {
  return {}
}

/**
 * Check if the tool has prompt enhancement capability
 */
export function hasPromptFeature(config: PayloadBuilderConfig): boolean {
  const props = config.tool.parameter_schema?.properties || {}
  return 'prompt' in props
}

/**
 * Warn about data URLs in payload - they should ideally be uploaded first.
 * The backend will handle them gracefully, but it's not optimal.
 */
function warnAboutDataUrls(payload: Record<string, any>): void {
  for (const [key, value] of Object.entries(payload)) {
    if (typeof value === 'string' && value.startsWith('data:')) {
      console.error(`[PayloadBuilder] DATA URL DETECTED in field '${key}'!`, {
        field: key,
        dataUrlLength: value.length,
        preview: value.substring(0, 50) + '...',
        // Log stack trace to find where this came from
        stack: new Error().stack
      })
    }
  }
}

/**
 * Build the complete captured state for async job submission.
 * Returns { parameters: {...}, promptOptions: {...} }
 */
export function buildCapturedState(
  config: PayloadBuilderConfig,
  state: PayloadBuilderState,
  uploadResults: PreUploadResult = {}
): { parameters: Record<string, any>; promptOptions?: any } {
  const params = extractParameters(config, state)
  const derived = computeDerivedFields(config, state)

  const result = {
    // Unified tool parameters from parameter_schema: prompt, images, mask,
    // dimensions, seed, plus tuning params (steps, cfg, sampler, etc.) and
    // mask/media upload results.
    parameters: {
      ...params,
      ...derived,
      ...uploadResults,
    },
    // Prompt enhancement options
    promptOptions: state.globalPrefs.promptOptions ? { ...state.globalPrefs.promptOptions } : undefined,
  }

  // Warn if data URLs are present (backend will handle, but not optimal)
  warnAboutDataUrls(result.parameters)

  return result
}
