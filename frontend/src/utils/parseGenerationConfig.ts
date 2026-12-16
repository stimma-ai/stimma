/**
 * Pure function to parse a saved generation config into structured updates.
 * Used by "generate more like this" and "go to tool" features.
 */

import { recordedWay, type PromptWay } from './fluentSubmit.ts'

export interface SourceInput {
  path: string
  mediaId?: number
  filename?: string
  hash?: string
  width?: number
  height?: number
  role?: string
  _preprocessor?: string | null
  _flip?: { horizontal?: boolean; vertical?: boolean; rotation?: number } | null
  _crop?: { x: number; y: number; width: number; height: number } | null
}

export interface LoraConfig {
  lora: string
  weight: number
}

import type { RecordedChainStep } from './postProcessingChain'
import { OUTPAINT_EXPAND_FIELDS } from './taskTypeValidation.ts'
import type { CarriedSizePolicy } from './resolutionPolicy'

export interface GenerationConfigUpdate {
  // Prompt-related
  prompt?: string
  negative_prompt?: string
  promptOptions?: {
    autoImprove?: {
      enabled: boolean
      instructions: string
    }
    /** Fluent, Direct or Raw, when the source recorded which it was made with. */
    way?: PromptWay
  }

  // Model parameters (keyed by param name)
  modelParams: Record<string, any>

  // LoRAs to apply
  loras?: LoraConfig[]

  // Signal to disable all existing loras (e.g., when using caption-only source)
  disableAllLoras?: boolean

  // Source inputs
  inputImages?: SourceInput[]
  videoImages?: {
    startImage?: SourceInput
    endImage?: SourceInput
  }

  // Post-processing chain recorded in the image's lineage (the steps that ran).
  // Merged LoRA-style into the on-screen chain by applyAdaptedConfig.
  postProcessingChain?: RecordedChainStep[]

  // Shape carried by a tool hop (ratio + whether it followed the image).
  // Size deliberately stays with the target tool.
  sizePolicy?: CarriedSizePolicy
}

/**
 * Params a tool hop carries by name when the target tool declares the same
 * one. These describe the work (how far to grow the canvas), not one tool's
 * sampling, so they travel; everything else stays at the target's defaults.
 */
export const HOP_CARRIED_PARAMS: readonly string[] = [...OUTPAINT_EXPAND_FIELDS]

/** The HOP_CARRIED_PARAMS the source tool declares, with their current values. */
export function hopCarriedParams(
  sourceParamNames: readonly string[],
  values: Record<string, any>,
): Record<string, any> {
  const carried: Record<string, any> = {}
  for (const name of HOP_CARRIED_PARAMS) {
    if (sourceParamNames.includes(name) && values[name] !== undefined) carried[name] = values[name]
  }
  return carried
}

export interface ParseOptions {
  /** Whether the tool supports prompts (prompt in parameter_schema) */
  hasPrompt: boolean
  /** Whether the tool has frame_count param (video generation) */
  hasFrameCount: boolean
  /** Whether the tool has a duration param (modern video generation) */
  hasDuration: boolean
  /** Whether the tool has resolution param (upscale) */
  hasResolution: boolean
  /** Whether the tool uses video frames (start_image in parameter_schema) */
  hasVideoFrames: boolean
  /** The target tool's declared param names (parameter_schema properties). */
  paramNames?: readonly string[]
}

/**
 * Parse a generation config object into structured updates.
 *
 * @param data - The saved generation data (from sessionStorage)
 *               This is the flat API response from /api/generate/config-from-media
 * @param options - Context about the target tool
 * @returns Structured updates to apply to UI state, or null if invalid
 */
export function parseGenerationConfig(
  data: any,
  options: ParseOptions
): GenerationConfigUpdate | null {
  // The API returns a flat structure with all params at the top level
  if (!data) return null

  const result: GenerationConfigUpdate = {
    modelParams: {},
  }

  // --- Prompt handling ---
  // Priority: original prompt with wildcards > generated prompt
  const promptMetadata = data.prompt_metadata
  if (promptMetadata?.original_prompt) {
    result.prompt = promptMetadata.original_prompt

    // Restore auto-improve settings if available
    if (promptMetadata.auto_improve_enabled !== undefined) {
      result.promptOptions = {
        autoImprove: {
          enabled: promptMetadata.auto_improve_enabled || false,
          instructions: promptMetadata.auto_improve_instructions || ''
        }
      }
    }
  } else if (data.prompt && options.hasPrompt) {
    result.prompt = data.prompt
  }
  // The way it was made with (Fluent, Direct, Raw), even with an empty prompt.
  const way = recordedWay(promptMetadata?.prompt_way)
  if (way) result.promptOptions = { ...result.promptOptions, way }

  // Negative prompt
  if (data.negative_prompt !== undefined) {
    result.negative_prompt = data.negative_prompt
  }

  // --- LoRAs ---
  // Handle disable_all_loras flag (e.g., caption-only source images)
  if (data.disable_all_loras) {
    result.disableAllLoras = true
    result.loras = []
  } else {
    // Handle both new 'loras' and legacy 'selected_loras' field names
    const lorasList = data.loras || data.selected_loras
    if (lorasList && lorasList.length > 0) {
      result.loras = lorasList.map((l: any) => ({
        lora: l.lora || l.path,  // API may return 'path' instead of 'lora'
        weight: l.weight ?? 1.0
      }))
    }
  }

  // --- Model parameters ---
  // Universal params (always transferred)
  if (data.width !== undefined) result.modelParams.width = data.width
  if (data.height !== undefined) result.modelParams.height = data.height

  // Tool-specific params — the backend sends these only when remixing back
  // into the exact tool that made the image
  if (data.cfg !== undefined) result.modelParams.cfg = data.cfg
  if (data.steps !== undefined) result.modelParams.steps = data.steps
  if (data.sampler !== undefined) result.modelParams.sampler = data.sampler
  if (data.scheduler !== undefined) result.modelParams.scheduler = data.scheduler
  if (data.denoise !== undefined) result.modelParams.denoise = data.denoise
  if (data.shift !== undefined) result.modelParams.shift = data.shift

  // Video generation specific (tools with frame_count param)
  if (options.hasDuration && data.duration !== undefined) {
    result.modelParams.duration = data.duration
  }
  if (options.hasFrameCount) {
    if (data.frame_count !== undefined) result.modelParams.frameCount = data.frame_count
    if (data.fps !== undefined) result.modelParams.fps = data.fps
    if (data.lightning !== undefined) result.modelParams.lightning = data.lightning
  }

  // Upscale specific (tools with resolution param)
  if (options.hasResolution) {
    if (data.resolution !== undefined) result.modelParams.resolution = data.resolution
  }

  // Same-named params a tool hop carried (see HOP_CARRIED_PARAMS), kept
  // only where the target tool declares them.
  if (data.carried_params && typeof data.carried_params === 'object') {
    for (const [name, value] of Object.entries(data.carried_params)) {
      if (HOP_CARRIED_PARAMS.includes(name) && options.paramNames?.includes(name)) {
        result.modelParams[name] = value
      }
    }
  }

  // --- Post-processing chain ---
  if (Array.isArray(data.post_processing_chain) && data.post_processing_chain.length > 0) {
    result.postProcessingChain = data.post_processing_chain
  }

  // --- Size policy (tool hop) ---
  if (data.size_policy && typeof data.size_policy.ratio === 'string') {
    result.sizePolicy = { ratio: data.size_policy.ratio, followShape: !!data.size_policy.followShape }
  }

  // --- Source inputs ---
  // Note: remix_source_input is handled by loadRemix() in ToolView,
  // which copies the image to the reference directory before setting inputImages.
  // parseGenerationConfig doesn't handle it because the copy is async.

  // --- Seed handling ---
  // Seed is tracked in remixSource for the "Use Seed" button.
  // Don't touch randomizeSeed here — only the explicit "Use Seed" action should change it.

  return result
}
