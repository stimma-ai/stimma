import { ref, watch, onUnmounted, getCurrentInstance } from 'vue'
import { makeStorageKey, makeProfileKey, makeToolProfileKey } from '../utils/storageKeys'
import { syncedStorage } from '../utils/workspaceStore'
import { isResolutionPolicy, type ResolutionPolicy } from '../utils/resolutionPolicy'
import { getToolDefaults } from '../utils/generationDefaults'
import { getCurrentProfileId } from './useProfile'
import { AUDIO_TASK_TYPES } from '../utils/taskTypeIcons'

/**
 * Generation preferences composable.
 *
 * Provides reactive containers for tool state. ToolView manages its own
 * persistence - this composable just provides the reactive refs.
 *
 * Tool schemas are the single source of truth for all parameters.
 */

// Storage key generation
function getUIStateKey(taskType: string, toolId?: number, fullToolId?: string): string {
  if (fullToolId) {
    return makeToolProfileKey(fullToolId, 'ui')
  }
  if (toolId !== undefined) {
    return makeStorageKey('tool', toolId, 'ui')
  }
  return makeProfileKey(taskType, 'ui')
}

/**
 * Tool params - generic bag for whatever the tool schema defines.
 * No hardcoded fields - tool schema is the source of truth.
 */
export type ToolParams = Record<string, any>

/**
 * UI-layer defaults for fields not in tool schemas.
 */
const UI_DEFAULTS: ToolParams = {
  seed: null,
  randomizeSeed: true,
}

export interface PromptOptionSetting {
  enabled: boolean
  instructions: string
  /** Fluent's Enhance level while enabled (absent: expand). */
  level?: 'fill' | 'expand'
}

/** Translate the outgoing prompt into `language` at generate time (after improve). */
export interface TranslateSetting {
  enabled: boolean
  language: string  // a code from promptLanguages.ts, e.g. 'zh-Hans'
}

export interface PromptOptions {
  autoImprove: PromptOptionSetting
  varyPrompt: PromptOptionSetting
  // Optional so existing persisted prefs / partial literals stay valid; the
  // generate-time pipeline and UI read them defensively.
  translate?: TranslateSetting
  // Raw: the prompt is sent exactly as typed (no wildcards, comments, brackets,
  // Enhance or Translate), for prompts another stage will process.
  raw?: boolean
  // Direct: no model reads the prompt. {a|b} lists, saved wildcards and segments fill
  // in, [brackets] unwrap and # lines drop (the classic pipeline). Raw wins over it.
  direct?: boolean
  // LoRA choices in the prompt menu (both on unless set false): put each used LoRA's
  // trigger words in the prompt (Fluent and Direct), and tell Fluent the LoRA notes.
  loraTriggers?: boolean
  loraNotes?: boolean
  // Fluent variety dial (0.0 grounded -> 1.0 wild; absent: default 0.55).
  variety?: number
}

export const DEFAULT_PROMPT_OPTIONS: PromptOptions = {
  // Enhance Prompt defaults ON for new state — it's family-aware (the style is
  // chosen from the tool's model) and showcases the app. Existing persisted
  // prefs keep whatever value they already have.
  autoImprove: { enabled: true, instructions: '' },
  varyPrompt: { enabled: false, instructions: '' },
  translate: { enabled: false, language: 'zh-Hans' },
}

export interface GlobalPrefs {
  prompt: string
  negative_prompt: string
  folder_path: string
  inputImages: any[]
  inputVideos: any[]
  inputAudios: any[]
  // Inpaint tools only: extra reference images (input_images[1:]). The mask
  // editor owns inputImages[0] (the inpaint target); refs live in their own
  // slot so target-replacing entry paths (drop, send-to-tool) can't eat them.
  inpaintRefImages: any[]
  promptOptions: PromptOptions
  autoMarkerIds: number[]
  // Per-tool agent note (rides the tool + any preset saved from it): standing
  // guidance co-edited by the user and the agent.
  agentInstructions: string
  // Media-batch: when true the media slot is a batch source (run once per item
  // in inputImages/inputVideos). batchField names the slot. The uniform batch
  // prep lives on the representative item (items[0]._scale/_flip/...), so there
  // is no separate prep object to persist.
  batchMode?: boolean
  batchField?: 'input_images' | 'input_videos'
}

/** Forever-mode concurrency setting that follows the tool provider's own limit. */
export const FOREVER_CONCURRENCY_AUTO = -1

export interface UIState {
  selectedGenerator: string
  selectedModel: string
  advancedExpanded: boolean
  aiPromptExpanded: boolean
  promptSettingsExpanded: boolean
  generateForeverMode: boolean
  // Max concurrent forever-mode jobs. 0 = unlimited; FOREVER_CONCURRENCY_AUTO =
  // the tool provider's own concurrency; null = the tool's default (Auto for
  // local tools, 2 for paid ones — see foreverConcurrencySetting in ToolView).
  generateForeverConcurrency: number | null
  // True once the user picks a concurrency themselves. Before this existed every
  // tool saved the old blanket default of 2; an unpicked 2 reads as null.
  generateForeverConcurrencyChosen?: boolean
  // Generate Forever auto-stop: images with no user changes. 0 = no limit;
  // null = the tool's default (50 for paid tools, none for local ones — see
  // foreverIdleLimitDefault in ToolView).
  generateForeverIdleLimit: number | null
  // True once the user picks a limit themselves. Before this existed every
  // tool saved the old blanket default of 50; an unpicked 50 reads as null.
  generateForeverIdleLimitChosen?: boolean
  batchSize: number  // Images queued per Run click (1-8). 1 = single generation.
  // Results become the input's next version instead of new items. Null = the
  // tool's default (on for upscalers; see ToolView).
  saveAsVersion: boolean | null
  imageMode: string
  layoutMode: 'studio' | 'stage'  // 'stage' = image primary (default), 'studio' = controls primary
  // Output-size policy for the resolution picker (shape/size, follow-image
  // flags). Null until ToolView seeds it from the tool schema. See
  // utils/resolutionPolicy.ts.
  resolutionPolicy: ResolutionPolicy | null
  /** Pre-policy lock flags, kept only so an old saved state can be migrated. */
  resolutionLockSize?: boolean
  resolutionLockArea?: boolean
}

export interface UseGenerationPreferencesOptions {
  taskType: string
  toolId?: number
  fullToolId?: string
}

export function useGenerationPreferences(options: UseGenerationPreferencesOptions) {
  const { taskType, toolId, fullToolId } = options

  // Text-to-audio prompts describe SOUND; the family-aware enhancer is tuned for
  // visual scenes and tends to rewrite audio prompts into nonsensical imagery, so
  // Enhance Prompt defaults OFF for audio tools (the user can still turn it on).
  // Matches `outputsAudio` in useToolSchemaFeatures (AUDIO_TASK_TYPES membership).
  const autoImproveDefaultEnabled = !(AUDIO_TASK_TYPES as readonly string[]).includes(taskType)
  const defaultPromptOptions = (): PromptOptions => ({
    ...DEFAULT_PROMPT_OPTIONS,
    autoImprove: { ...DEFAULT_PROMPT_OPTIONS.autoImprove, enabled: autoImproveDefaultEnabled },
  })

  const preferencesLoaded = ref(false)
  const isLoadingPreferences = ref(false)

  // Global preferences
  const globalPrefs = ref<GlobalPrefs>({
    prompt: '',
    negative_prompt: '',
    folder_path: '',
    inputImages: [],
    inputVideos: [],
    inputAudios: [],
    inpaintRefImages: [],
    promptOptions: defaultPromptOptions(),
    autoMarkerIds: [],
    agentInstructions: '',
    batchMode: false,
    batchField: 'input_images',
  })

  // UI state
  const uiState = ref<UIState>({
    selectedGenerator: '',
    selectedModel: '',
    advancedExpanded: false,
    aiPromptExpanded: true,
    promptSettingsExpanded: false,
    generateForeverMode: false,
    generateForeverConcurrency: null,  // The tool's default; resolved in ToolView
    generateForeverIdleLimit: null,  // The tool's default; resolved in ToolView
    batchSize: 1,
    saveAsVersion: null,
    imageMode: 'fit',
    layoutMode: 'stage',
    resolutionPolicy: null,
  })

  // Tool params - generic bag, schema is source of truth
  const modelParams = ref<ToolParams>({ ...UI_DEFAULTS })

  // --- Storage Functions ---

  function loadUIState(): void {
    if (!getCurrentProfileId()) return
    try {
      const saved = syncedStorage.getItem(getUIStateKey(taskType, toolId, fullToolId))
      if (saved) {
        const data = JSON.parse(saved)
        uiState.value = {
          selectedGenerator: data.selectedGenerator ?? '',
          selectedModel: data.selectedModel ?? '',
          advancedExpanded: data.advancedExpanded ?? false,
          aiPromptExpanded: data.aiPromptExpanded ?? true,
          promptSettingsExpanded: data.promptSettingsExpanded ?? false,
          // Never restored across reloads, and never taken from another client:
          // it's running here or it isn't.
          generateForeverMode: uiState.value.generateForeverMode,
          generateForeverConcurrency: (
            typeof data.generateForeverConcurrency === 'number'
            && (data.generateForeverConcurrencyChosen || data.generateForeverConcurrency !== 2)
          ) ? data.generateForeverConcurrency : null,
          generateForeverConcurrencyChosen: data.generateForeverConcurrencyChosen === true,
          generateForeverIdleLimit: (
            typeof data.generateForeverIdleLimit === 'number'
            && (data.generateForeverIdleLimitChosen || data.generateForeverIdleLimit !== 50)
          ) ? data.generateForeverIdleLimit : null,
          generateForeverIdleLimitChosen: data.generateForeverIdleLimitChosen === true,
          batchSize: Math.min(8, Math.max(1, data.batchSize ?? 1)),
          saveAsVersion: typeof data.saveAsVersion === 'boolean' ? data.saveAsVersion : null,
          imageMode: data.imageMode ?? 'fit',
          layoutMode: data.layoutMode === 'studio' ? 'studio' : 'stage',
          resolutionPolicy: isResolutionPolicy(data.resolutionPolicy) ? data.resolutionPolicy : null,
          resolutionLockSize: data.resolutionLockSize ?? false,
          resolutionLockArea: data.resolutionLockArea ?? false,
        }
      }
    } catch (err) {
      console.error(`Failed to load UI state for ${taskType}:`, err)
    }
  }

  function saveUIState(): void {
    if (!preferencesLoaded.value || isLoadingPreferences.value) return
    if (!getCurrentProfileId()) return
    try {
      // Never persist active forever mode so reloads always start disabled.
      const persistedUIState = {
        ...uiState.value,
        generateForeverMode: false
      }
      syncedStorage.setItem(getUIStateKey(taskType, toolId, fullToolId), JSON.stringify(persistedUIState))
    } catch (err) {
      console.error(`Failed to save UI state for ${taskType}:`, err)
    }
  }

  /**
   * Load tool params. Uses tool schema defaults merged with UI defaults.
   * No hardcoded fields - just merges whatever the schema provides.
   */
  function loadModelParams(_generator: string, _model: string, toolOrSchema?: any, _modelObj?: any): void {
    // Get defaults from tool schema
    let toolDefaults: ToolParams = {}
    if (toolOrSchema?.parameter_schema) {
      toolDefaults = getToolDefaults(toolOrSchema.parameter_schema)
    } else if (toolOrSchema) {
      toolDefaults = getToolDefaults(toolOrSchema)
    }

    // Merge: UI defaults + tool schema defaults
    const defaults = { ...UI_DEFAULTS, ...toolDefaults }
    modelParams.value = { ...defaults }
  }

  // Note: saveModelParams is a no-op - ToolView handles its own persistence
  function saveModelParams(): void {}

  // --- Public API ---

  function init(): void {
    isLoadingPreferences.value = true
    loadUIState()
    isLoadingPreferences.value = false
    preferencesLoaded.value = true
  }

  function onGeneratorChanged(generator: string, defaultModel?: string, schema?: any, modelObj?: any): void {
    uiState.value.selectedGenerator = generator
    if (defaultModel) {
      uiState.value.selectedModel = defaultModel
      loadModelParams(generator, defaultModel, schema, modelObj)
    }
    saveUIState()
  }

  function onModelChanged(model: string, schema?: any, modelObj?: any): void {
    uiState.value.selectedModel = model
    loadModelParams(uiState.value.selectedGenerator || '_tool_', model, schema, modelObj)
    saveUIState()
  }

  /**
   * Revert to tool schema defaults.
   */
  function revertToDefaults(toolOrSchema?: any): void {
    let toolDefaults: ToolParams = {}
    if (toolOrSchema?.parameter_schema) {
      toolDefaults = getToolDefaults(toolOrSchema.parameter_schema)
    } else if (toolOrSchema) {
      toolDefaults = getToolDefaults(toolOrSchema)
    }

    const defaults = { ...UI_DEFAULTS, ...toolDefaults }
    modelParams.value = {
      ...defaults,
      seed: Math.floor(Math.random() * 4294967296)
    }
  }

  function revertToDefaultsIncludingLoras(toolOrSchema?: any): void {
    revertToDefaults(toolOrSchema)
  }

  /** @deprecated */
  function getDefaults(): ToolParams {
    return { ...UI_DEFAULTS }
  }

  // Debounced saving for uiState
  let uiSaveTimeout: ReturnType<typeof setTimeout> | null = null

  function debouncedSaveUI(): void {
    if (uiSaveTimeout) clearTimeout(uiSaveTimeout)
    uiSaveTimeout = setTimeout(saveUIState, 500)
  }

  watch(uiState, debouncedSaveUI, { deep: true })

  // Flush any pending debounced saves immediately (used before profile switch)
  function flushPendingSaves(): void {
    if (uiSaveTimeout) {
      clearTimeout(uiSaveTimeout)
      uiSaveTimeout = null
      saveUIState()
    }
  }

  // Handle profile-will-change - flush pending saves to OLD profile's storage
  function handleProfileWillChange(): void {
    flushPendingSaves()
  }

  // Handle profile-changed - reload from new profile's storage
  function handleProfileChanged(): void {
    // Reset loaded state and reload from new profile's storage keys
    preferencesLoaded.value = false
    isLoadingPreferences.value = true

    // Cancel any pending saves (we already flushed in will-change)
    if (uiSaveTimeout) {
      clearTimeout(uiSaveTimeout)
      uiSaveTimeout = null
    }

    // Reset to defaults first
    globalPrefs.value = {
      prompt: '',
      negative_prompt: '',
      folder_path: '',
      inputImages: [],
      inputVideos: [],
      inputAudios: [],
      inpaintRefImages: [],
      promptOptions: defaultPromptOptions(),
      autoMarkerIds: [],
      agentInstructions: '',
      batchMode: false,
      batchField: 'input_images',
    }
    uiState.value = {
      selectedGenerator: '',
      selectedModel: '',
      advancedExpanded: false,
      aiPromptExpanded: true,
      promptSettingsExpanded: false,
      generateForeverMode: false,
      generateForeverConcurrency: null,
      generateForeverIdleLimit: null,
      batchSize: 1,
      saveAsVersion: null,
      imageMode: 'fit',
      layoutMode: 'stage',
      resolutionPolicy: null,
    }
    modelParams.value = { ...UI_DEFAULTS }

    // Reload from new profile's storage
    loadUIState()
    isLoadingPreferences.value = false
    preferencesLoaded.value = true
  }

  // Set up profile and account event listeners with cleanup
  if (typeof window !== 'undefined') {
    window.addEventListener('profile-will-change', handleProfileWillChange)
    window.addEventListener('profile-changed', handleProfileChanged)

    // Clean up listeners when component unmounts (if used in component context)
    const instance = getCurrentInstance()
    if (instance) {
      onUnmounted(() => {
        window.removeEventListener('profile-will-change', handleProfileWillChange)
        window.removeEventListener('profile-changed', handleProfileChanged)
      })
    }
  }

  return {
    globalPrefs,
    modelParams,
    uiState,
    preferencesLoaded,
    isLoadingPreferences,
    init,
    onGeneratorChanged,
    onModelChanged,
    revertToDefaults,
    revertToDefaultsIncludingLoras,
    getDefaults,
    saveModelParams,
    saveUIState,
    flushPendingSaves,
    loadUIState,
    loadModelParams
  }
}

// Legacy export for backwards compatibility
export type ModelDefaults = ToolParams
