import { h } from 'vue'
import type { MediaType } from './mediaTypes'
import { toolParameterProperties, type ToolSchemaSource } from './toolSchemaUtils.ts'

/**
 * Centralized task type icons and labels
 * Used by: NavigationSidebar, SendToToolMenu, MediaContextMenu, AllToolsView
 */

// Audio-output task types — the canonical set for `outputsAudio`-style checks
// elsewhere (useToolSchemaFeatures, useGenerationPreferences) instead of a
// `task_type.includes('audio')` substring match, which only matches
// 'text-to-audio' and misses 'text-to-music' / 'text-to-speech'.
export const AUDIO_TASK_TYPES = ['text-to-audio', 'text-to-music', 'text-to-speech', 'audio-to-audio'] as const

/**
 * Improved task-generic glyphs (the 12 redrawn variants).
 *
 * These are full inner-SVG fragments (multiple shapes, mixed fill/stroke) rather
 * than single path strings, because several glyphs (sparkle, brush, dashed
 * frame, corner-bracket upscalers) cannot be expressed as one path. The shared
 * `ToolIcon.vue` renders these via `getTaskTypeIconSvg()`. The legacy
 * single-path `TASK_TYPE_ICON_PATHS` map below is kept intact so existing
 * callers of `getTaskTypeIconPath()` / `createTaskTypeIconComponent()` keep
 * working unchanged.
 *
 * Each fragment expects a `viewBox="0 0 24 24"` wrapper with
 * `stroke="currentColor"`; embedded `fill="currentColor"` accents inherit the
 * tint. The `filter` glyph uses `#17171c` knockout dots to match the mock's
 * neutral tile; on a Cloud ring tile the dots read against the same dark inner
 * background, so this matches the mock exactly.
 */
export const TASK_TYPE_ICON_SVGS: Record<string, string> = {
  'text-to-image': '<rect x="3" y="3" width="18" height="18" rx="2.5"/><circle cx="8.5" cy="8.5" r="1.6"/><path d="M21 15l-5-5L5 21"/><path d="M17.5 2.5l.6 1.5 1.5.6-1.5.6-.6 1.5-.6-1.5L15 5.1l1.5-.6z" fill="currentColor" stroke="none"/>',
  'image-to-image': '<rect x="2.5" y="5" width="10.5" height="10.5" rx="2"/><rect x="11" y="8.5" width="10.5" height="10.5" rx="2"/>',
  'inpaint-image': '<rect x="3" y="3" width="18" height="18" rx="2.5"/><path d="M14.5 8.5l-6 6a1.5 1.5 0 0 0-.4.7L7.5 17l1.8-.6a1.5 1.5 0 0 0 .7-.4l6-6z"/><path d="M14.5 8.5l1.8-1.8a1.1 1.1 0 0 1 1.6 1.6l-1.8 1.8z" fill="currentColor"/>',
  'erase-image': '<path d="M8.5 20.5L3.9 15.9a1.6 1.6 0 0 1 0-2.3L13.6 4a1.6 1.6 0 0 1 2.3 0l4.2 4.2a1.6 1.6 0 0 1 0 2.3l-10 10z"/><path d="M8.5 9.2l6.3 6.3"/><path d="M9 20.5h11"/>',
  'outpaint-image': '<rect x="8.5" y="8.5" width="7" height="7" rx="1"/><path d="M5 8V5h3M16 5h3v3M19 16v3h-3M8 19H5v-3"/>',
  'text-to-video': '<rect x="2.5" y="6" width="15" height="12" rx="2"/><path d="M17.5 10l4-2.5v9l-4-2.5z"/><path d="M6 9.5h0.01M6 14.5h0.01"/>',
  'image-to-video': '<rect x="2.5" y="6" width="15" height="12" rx="2"/><path d="M17.5 10l4-2.5v9l-4-2.5z"/><path d="M8 9.5l4 2.5-4 2.5z" fill="currentColor" stroke="none"/>',
  'reference-to-video': '<rect x="2.5" y="6" width="15" height="12" rx="2"/><path d="M17.5 10l4-2.5v9l-4-2.5z"/><path d="M5.5 9h3M5.5 12h5M5.5 15h3"/>',
  'video-to-video': '<rect x="2.5" y="6" width="15" height="12" rx="2"/><path d="M17.5 10l4-2.5v9l-4-2.5z"/><path d="M6.5 9h5M6.5 12h5M6.5 15h5"/>',
  'video-stitch': '<rect x="2.5" y="7" width="8" height="10" rx="1.5"/><rect x="13.5" y="7" width="8" height="10" rx="1.5"/><path d="M12 5v14" stroke-dasharray="2 2"/>',
  'video-extend': '<rect x="2.5" y="7" width="11" height="10" rx="1.5"/><path d="M16.5 12h5M19 9.5l2.5 2.5-2.5 2.5"/>',
  'upscale-image': '<path d="M4 8V5a1 1 0 0 1 1-1h3"/><path d="M20 8V5a1 1 0 0 0-1-1h-3"/><path d="M4 16v3a1 1 0 0 0 1 1h3"/><path d="M20 16v3a1 1 0 0 0-1 1h-3"/><rect x="9" y="9" width="6" height="6" rx="1"/>',
  'upscale-video': '<path d="M4 8V5a1 1 0 0 1 1-1h3"/><path d="M20 8V5a1 1 0 0 0-1-1h-3"/><path d="M4 16v3a1 1 0 0 0 1 1h3"/><path d="M20 16v3a1 1 0 0 0-1 1h-3"/><path d="M10 9.2l5 2.8-5 2.8z" fill="currentColor" stroke="none"/>',
  'remove-background': '<rect x="3" y="3" width="18" height="18" rx="2.5" stroke-dasharray="3 2.5"/><circle cx="12" cy="10.5" r="3"/><path d="M6.5 19c1.1-2.6 3.1-4 5.5-4s4.4 1.4 5.5 4"/>',
  'process-image': '<rect x="3" y="3" width="18" height="18" rx="2.5"/><path d="M12 7.2l1.25 3.55L16.8 12l-3.55 1.25L12 16.8l-1.25-3.55L7.2 12l3.55-1.25z" fill="currentColor" stroke="none"/>',
  'text-to-audio': '<path d="M4 10v4M8 7v10M12 4v16M16 8v8M20 11v2" stroke-linecap="round"/>',
  'text-to-music': '<path d="M9 17V5l11-2v12"/><circle cx="6" cy="17" r="3"/><circle cx="17" cy="15" r="3"/>',
  'text-to-speech': '<rect x="9" y="2" width="6" height="11" rx="3"/><path d="M5 10a7 7 0 0 0 14 0"/><path d="M12 17v4M9 21h6"/>',
  'audio-to-audio': '<path d="M3 10v4M6 7v10M9 9v6M15 9v6M18 7v10M21 10v4"/><path d="M11 12h2M12 11l1 1-1 1"/>',
  'speech-to-text': '<rect x="4" y="3" width="5" height="9" rx="2.5"/><path d="M2 10a4.5 4.5 0 0 0 9 0M6.5 14.5V17"/><path d="M14 7h8M14 12h8M14 17h6"/>',
  'lip-sync': '<circle cx="12" cy="12" r="9"/><path d="M8.5 15a4.5 4.5 0 0 0 7 0" stroke-linecap="round"/><circle cx="8.6" cy="9.4" r="0.9" fill="currentColor" stroke="none"/><circle cx="15.4" cy="9.4" r="0.9" fill="currentColor" stroke="none"/>',
  'filter': '<path d="M5 7h14M5 12h14M5 17h14"/><circle cx="9" cy="7" r="2" fill="#17171c"/><circle cx="15" cy="12" r="2" fill="#17171c"/><circle cx="8" cy="17" r="2" fill="#17171c"/>',
}

// Default task-generic glyph fragment for unknown task types (wrench).
export const DEFAULT_TASK_TYPE_ICON_SVG =
  '<path d="M14.7 6.3a4 4 0 0 0-5.2 5.2L4 17l3 3 5.5-5.5a4 4 0 0 0 5.2-5.2l-2.6 2.6-2.3-.6-.6-2.3z"/>'

/**
 * Get the improved task-generic glyph as an inner-SVG fragment for ToolIcon.
 * Wrap in `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ...>`.
 */
export function getTaskTypeIconSvg(taskType: string): string {
  return TASK_TYPE_ICON_SVGS[taskType] || DEFAULT_TASK_TYPE_ICON_SVG
}

// SVG path data for each task type (Heroicons outline style, 24x24 viewBox)
export const TASK_TYPE_ICON_PATHS: Record<string, string> = {
  'text-to-image': 'M9.813 15.904L9 18.75l-.813-2.846a4.5 4.5 0 00-3.09-3.09L2.25 12l2.846-.813a4.5 4.5 0 003.09-3.09L9 5.25l.813 2.846a4.5 4.5 0 003.09 3.09L15.75 12l-2.846.813a4.5 4.5 0 00-3.09 3.09zM18.259 8.715L18 9.75l-.259-1.035a3.375 3.375 0 00-2.455-2.456L14.25 6l1.036-.259a3.375 3.375 0 002.455-2.456L18 2.25l.259 1.035a3.375 3.375 0 002.456 2.456L21.75 6l-1.035.259a3.375 3.375 0 00-2.456 2.456zM16.894 20.567L16.5 21.75l-.394-1.183a2.25 2.25 0 00-1.423-1.423L13.5 18.75l1.183-.394a2.25 2.25 0 001.423-1.423l.394-1.183.394 1.183a2.25 2.25 0 001.423 1.423l1.183.394-1.183.394a2.25 2.25 0 00-1.423 1.423z',
  'image-to-image': 'm16.862 4.487 1.687-1.688a1.875 1.875 0 1 1 2.652 2.652L10.582 16.07a4.5 4.5 0 0 1-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 0 1 1.13-1.897l8.932-8.931Zm0 0L19.5 7.125M18 14v4.75A2.25 2.25 0 0 1 15.75 21H5.25A2.25 2.25 0 0 1 3 18.75V8.25A2.25 2.25 0 0 1 5.25 6H10',
  'inpaint-image': 'M9.53 16.122a3 3 0 0 0-5.78 1.128 2.25 2.25 0 0 1-2.4 2.245 4.5 4.5 0 0 0 8.4-2.245c0-.399-.078-.78-.22-1.128Zm0 0a15.998 15.998 0 0 0 3.388-1.62m-5.043-.025a15.994 15.994 0 0 1 1.622-3.395m3.42 3.42a15.995 15.995 0 0 0 4.764-4.648l3.876-5.814a1.151 1.151 0 0 0-1.597-1.597L14.146 6.32a15.996 15.996 0 0 0-4.649 4.763m3.42 3.42a6.776 6.776 0 0 0-3.42-3.42',
  'erase-image': 'm12 12.75 4.5-4.5m-9.44 9.44 10.6-10.6a1.6 1.6 0 0 1 2.27 0l2.37 2.37a1.6 1.6 0 0 1 0 2.27L11.7 20.25H7.06l-3.32-3.32a1.6 1.6 0 0 1 0-2.27ZM9 20.25h11.25',
  'outpaint-image': 'M3.75 3.75v4.5m0-4.5h4.5m-4.5 0L9 9M3.75 20.25v-4.5m0 4.5h4.5m-4.5 0L9 15M20.25 3.75h-4.5m4.5 0v4.5m0-4.5L15 9m5.25 11.25h-4.5m4.5 0v-4.5m0 4.5L15 15',
  'text-to-video': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'image-to-video': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'reference-to-video': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'video-to-video': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'video-stitch': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'video-extend': 'm15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z',
  'upscale-image': 'M3.75 3.75v4.5m0-4.5h4.5m-4.5 0L9 9M3.75 20.25v-4.5m0 4.5h4.5m-4.5 0L9 15M20.25 3.75h-4.5m4.5 0v4.5m0-4.5L15 9m5.25 11.25h-4.5m4.5 0v-4.5m0 4.5L15 15',
  'upscale-video': 'M3.75 3.75v4.5m0-4.5h4.5m-4.5 0L9 9M3.75 20.25v-4.5m0 4.5h4.5m-4.5 0L9 15M20.25 3.75h-4.5m4.5 0v4.5m0-4.5L15 9m5.25 11.25h-4.5m4.5 0v-4.5m0 4.5L15 15',
  'remove-background': 'M15.75 6a3.75 3.75 0 1 1-7.5 0 3.75 3.75 0 0 1 7.5 0ZM4.501 20.118a7.5 7.5 0 0 1 14.998 0A17.933 17.933 0 0 1 12 21.75c-2.676 0-5.216-.584-7.499-1.632Z',
  'process-image': 'M12 3v2.25m6.364.386-1.591 1.591M21 12h-2.25m-.386 6.364-1.591-1.591M12 18.75V21m-4.773-4.227-1.591 1.591M5.25 12H3m4.227-4.773L5.636 5.636M15.75 12a3.75 3.75 0 1 1-7.5 0 3.75 3.75 0 0 1 7.5 0Z',
  'text-to-audio': 'M19.114 5.636a9 9 0 0 1 0 12.728M16.463 8.288a5.25 5.25 0 0 1 0 7.424M6.75 8.25l4.72-4.72a.75.75 0 0 1 1.28.53v15.88a.75.75 0 0 1-1.28.53l-4.72-4.72H4.51c-.88 0-1.704-.507-1.938-1.354A9.01 9.01 0 0 1 2.25 12c0-.833.112-1.64.322-2.406C2.806 8.747 3.63 8.25 4.51 8.25H6.75Z',
  'text-to-music': 'M9 9l10.5-3m0 6.553v3.75a2.25 2.25 0 0 1-1.632 2.163l-1.32.377a1.803 1.803 0 1 1-.99-3.467l2.31-.66a2.25 2.25 0 0 0 1.632-2.163zm0 0V2.25L9 5.25v10.303m0 0v3.75a2.25 2.25 0 0 1-1.632 2.163l-1.32.377a1.803 1.803 0 0 1-.99-3.467l2.31-.66A2.25 2.25 0 0 0 9 15.553z',
  'text-to-speech': 'M12 18.75a6 6 0 0 0 6-6v-1.5m-6 7.5a6 6 0 0 1-6-6v-1.5m6 7.5v3.75m-3.75 0h7.5M12 15.75a3 3 0 0 1-3-3V4.5a3 3 0 1 1 6 0v8.25a3 3 0 0 1-3 3Z',
  'audio-to-audio': 'M3 10v4m3-7v10m3-8v6m6-6v6m3-8v10m3-7v4M11 12h2m-1-1 1 1-1 1',
  'speech-to-text': 'M6.5 14.5A4.5 4.5 0 0 1 2 10m4.5 4.5A4.5 4.5 0 0 0 11 10M6.5 14.5V17M14 7h8m-8 5h8m-8 5h6',
  'lip-sync': 'M15.182 15.182a4.5 4.5 0 0 1-6.364 0M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-5.25-4.5h.008v.008h-.008V7.5Zm-6.75 0h.008v.008H9V7.5Z',
}

// Gradient classes for each task type (used for icon backgrounds in AllToolsView, etc.)
export const TASK_TYPE_GRADIENT_CLASSES: Record<string, string> = {
  'text-to-image': 'bg-gradient-to-br from-violet-500/80 to-violet-700/80',
  'image-to-image': 'bg-gradient-to-br from-blue-500/80 to-blue-700/80',
  'inpaint-image': 'bg-gradient-to-br from-rose-500/80 to-rose-700/80',
  'erase-image': 'bg-gradient-to-br from-fuchsia-500/80 to-fuchsia-700/80',
  'outpaint-image': 'bg-gradient-to-br from-pink-500/80 to-pink-700/80',
  'text-to-video': 'bg-gradient-to-br from-emerald-500/80 to-emerald-700/80',
  'image-to-video': 'bg-gradient-to-br from-teal-500/80 to-teal-700/80',
  'reference-to-video': 'bg-gradient-to-br from-teal-500/80 to-teal-700/80',
  'video-to-video': 'bg-gradient-to-br from-lime-500/80 to-green-700/80',
  'video-stitch': 'bg-gradient-to-br from-cyan-500/80 to-cyan-700/80',
  'video-extend': 'bg-gradient-to-br from-sky-500/80 to-sky-700/80',
  'upscale-image': 'bg-gradient-to-br from-amber-500/80 to-amber-700/80',
  'upscale-video': 'bg-gradient-to-br from-orange-500/80 to-orange-700/80',
  'remove-background': 'bg-gradient-to-br from-indigo-500/80 to-indigo-700/80',
  'process-image': 'bg-gradient-to-br from-red-500/80 to-rose-700/80',
  'text-to-audio': 'bg-gradient-to-br from-fuchsia-500/80 to-fuchsia-700/80',
  'text-to-music': 'bg-gradient-to-br from-purple-500/80 to-purple-700/80',
  'text-to-speech': 'bg-gradient-to-br from-green-500/80 to-green-700/80',
  'audio-to-audio': 'bg-gradient-to-br from-cyan-500/80 to-teal-700/80',
  'speech-to-text': 'bg-gradient-to-br from-slate-500/80 to-slate-700/80',
  'lip-sync': 'bg-gradient-to-br from-yellow-500/80 to-yellow-700/80',
}

export const DEFAULT_TASK_TYPE_GRADIENT_CLASS = 'bg-gradient-to-br from-gray-500/80 to-gray-700/80'

/**
 * Get the gradient class for a task type icon background
 */
export function getTaskTypeGradientClass(taskType: string): string {
  return TASK_TYPE_GRADIENT_CLASSES[taskType] || DEFAULT_TASK_TYPE_GRADIENT_CLASS
}

// Default icon for unknown task types (wrench/tool icon)
export const DEFAULT_TASK_TYPE_ICON_PATH = 'M11.42 15.17L17.25 21A2.652 2.652 0 0021 17.25l-5.877-5.877M11.42 15.17l2.496-3.03c.317-.384.74-.626 1.208-.766M11.42 15.17l-4.655 5.653a2.548 2.548 0 11-3.586-3.586l6.837-5.63m5.108-.233c.55-.164 1.163-.188 1.743-.14a4.5 4.5 0 004.486-6.336l-3.276 3.277a3.004 3.004 0 01-2.25-2.25l3.276-3.276a4.5 4.5 0 00-6.336 4.486c.091 1.076-.071 2.264-.904 2.95l-.102.085m-1.745 1.437L5.909 7.5H4.5L2.25 3.75l1.5-1.5L7.5 4.5v1.409l4.26 4.26m-1.745 1.437l1.745-1.437m6.615 8.206L15.75 15.75M4.867 19.125h.008v.008h-.008v-.008z'

// Human-readable labels for each task type
export const TASK_TYPE_LABELS: Record<string, string> = {
  'text-to-image': 'Generate image',
  'image-to-image': 'Image to image',
  'inpaint-image': 'Inpaint',
  'erase-image': 'Erase',
  'outpaint-image': 'Outpaint',
  'text-to-video': 'Text to video',
  'image-to-video': 'Image to video',
  'reference-to-video': 'Reference to video',
  'video-to-video': 'Video to video',
  'video-stitch': 'Video stitch',
  'video-extend': 'Video extend',
  'upscale-image': 'Upscale image',
  'upscale-video': 'Upscale video',
  'remove-background': 'Background removal',
  'process-image': 'Process image',
  'text-to-audio': 'Text to audio',
  'text-to-music': 'Text to music',
  'text-to-speech': 'Text to speech',
  'audio-to-audio': 'Audio to audio',
  'speech-to-text': 'Speech to text',
  'lip-sync': 'Lip sync',
  'detect-objects': 'Detect objects',
  'filter': 'Filter',
  'utility': 'Utility',
}

// What a task does, said as something to do with the media in hand. Menus that
// act on media use these; a task without one keeps its label.
const TASK_TYPE_ACTIONS: Record<string, string> = {
  'image-to-image': 'Edit',
  'image-to-video': 'Make a video',
  'reference-to-video': 'Video from references',
  'video-extend': 'Extend',
  'upscale-image': 'Upscale',
  'upscale-video': 'Upscale',
  'remove-background': 'Remove background',
}

// Display order for task type groups in menus
export const TASK_TYPE_ORDER = [
  'text-to-image',
  'image-to-image',
  'inpaint-image',
  'erase-image',
  'outpaint-image',
  'image-to-video',
  'reference-to-video',
  'text-to-video',
  'video-to-video',
  'process-image',
  'upscale-image',
  'remove-background',
  'filter',
  'upscale-video',
  'video-stitch',
  'video-extend',
  'lip-sync',
  'text-to-music',
  'text-to-speech',
  'text-to-audio',
  'audio-to-audio',
  'speech-to-text',
]

// Media-input transform tasks → which media type(s) they consume as their
// primary input. This is the single source of truth for "what can be sent to
// a tool", replacing the old IMAGE_INPUT_TASK_TYPES / VIDEO_INPUT_TASK_TYPES
// arrays. A task type appears here only if it is a media→media transform you
// can drop a library item onto; data-producing tasks like detect-objects are
// intentionally absent. Individual tools can OVERRIDE the accepted set per
// input slot via `x-accept-media` in their parameter_schema (see
// getToolDeclaredAcceptMedia) — e.g. a video-only filter declares ["video"]
// even though `filter` defaults to both here.
export const TASK_INPUT_MEDIA: Record<string, Array<'image' | 'video' | 'audio'>> = {
  'image-to-image': ['image'],
  'inpaint-image': ['image'],
  'erase-image': ['image'],
  'outpaint-image': ['image'],
  'image-to-video': ['image'],
  'reference-to-video': ['image', 'video', 'audio'],
  'upscale-image': ['image'],
  'remove-background': ['image'],
  'process-image': ['image'],
  // Built-in filters mostly apply to stills and (per-frame) video alike; a
  // few (e.g. reverse) are video-only via their own x-accept-media override.
  'filter': ['image', 'video'],
  'video-to-video': ['video'],
  'upscale-video': ['video'],
  'video-stitch': ['video'],
  'video-extend': ['video'],
  // Lip-sync drives a face (image or video) with an audio track.
  'lip-sync': ['image', 'video', 'audio'],
  // Audio generation. Audio input (voice/reference conditioning) is OPTIONAL and
  // per-tool — only tools that actually declare an input_audios slot accept audio,
  // enforced by the schema check in isToolCompatibleWithMediaType. Listed here so
  // audio-conditioned tools group/route under this bucket.
  'text-to-audio': ['audio'],
  'text-to-music': ['audio'],
  'text-to-speech': ['audio'],
  'audio-to-audio': ['audio'],
  'speech-to-text': ['audio'],
}

function taskTypesAccepting(target: 'image' | 'video' | 'audio'): string[] {
  return Object.keys(TASK_INPUT_MEDIA).filter(tt => TASK_INPUT_MEDIA[tt].includes(target))
}

/**
 * Get eligible task types for a given media type. Used for grouping/routing
 * (which task-type buckets a dropped item can target), NOT for the final
 * per-tool eligibility decision (that's isToolCompatibleWithMediaType, which
 * also honors per-tool x-accept-media overrides).
 *
 * Returns an empty array for unsupported media types (audio, text, grid).
 */
export function getEligibleTaskTypesForMediaType(mediaType: MediaType | null): string[] {
  switch (mediaType) {
    case 'image':
    case 'set':
      // Sets default to image tools; caller should pass actual content type when known
      return taskTypesAccepting('image')
    case 'video':
      // A video can be used anywhere an image can (we grab a frame), in addition to
      // native video tasks. Keeps drag/send affordances from graying out image tools
      // when dragging a video.
      return Array.from(new Set([...taskTypesAccepting('video'), ...taskTypesAccepting('image')]))
    case 'audio':
      // Audio only routes to audio-input tasks — no cross-media bridge.
      return taskTypesAccepting('audio')
    case 'text':
    case 'grid':
    case 'sprite':
    case 'package':
    case null:
    default:
      return []
  }
}

// Media-input parameter slots → the media type they default to. A tool can
// narrow/override this per slot with `x-accept-media: ['image'|'video'|'audio', ...]`.
// The catalog summary's parameter outline keeps these slots (backend
// OUTLINE_PARAMETER_NAMES; a backend test holds the two together).
const MEDIA_INPUT_SLOT_DEFAULTS: Record<string, 'image' | 'video' | 'audio'> = {
  input_images: 'image',
  input_image: 'image',
  start_image: 'image',
  source_image: 'image',
  image: 'image',
  input_videos: 'video',
  input_video: 'video',
  input_audios: 'audio',
  input_audio: 'audio',
}

const MEDIA_VALUES = new Set(['image', 'video', 'audio'])

/**
 * Read a tool's declared accepted input media from its parameter_schema's
 * media-input slots, honoring per-slot `x-accept-media` overrides.
 *
 * Returns the accepted set when a parameter_schema is present — INCLUDING an
 * empty set when the schema has no media-input slot (the tool definitively
 * accepts no media input, e.g. a pure text→audio model). Returns null only when
 * no parameter_schema is available at all (e.g. an orphaned pin), so callers can
 * fall back to the task-type defaults in TASK_INPUT_MEDIA.
 */
export function getToolDeclaredAcceptMedia(
  tool: ToolSchemaSource
): Set<'image' | 'video' | 'audio'> | null {
  // A catalog summary's outline keeps exactly these slots, so it answers the
  // same as the full schema.
  const props = toolParameterProperties(tool)
  if (!props || typeof props !== 'object') return null
  const accepted = new Set<'image' | 'video' | 'audio'>()
  for (const [slot, defaultType] of Object.entries(MEDIA_INPUT_SLOT_DEFAULTS)) {
    const schema = props[slot]
    if (!schema) continue
    const declared = Array.isArray(schema['x-accept-media']) ? schema['x-accept-media'] : null
    if (declared) {
      for (const m of declared) if (MEDIA_VALUES.has(m)) accepted.add(m)
    } else {
      accepted.add(defaultType)
    }
  }
  return accepted
}

/**
 * Check if a tool is compatible with a given media type.
 * Returns { compatible, reason } for use in compatibility maps.
 *
 * A tool is a valid drop/send target for `mediaType` when it has a media→media
 * transform task type (TASK_INPUT_MEDIA) whose accepted media — taken from the
 * tool's own `x-accept-media` slot declaration when present, else the task-type
 * default — includes `mediaType`. Videos additionally bridge into image slots
 * (we grab a frame), matching the MediaPicker's behavior.
 */
export function isToolCompatibleWithMediaType(
  tool: { task_type?: string; task_types?: string[] } & ToolSchemaSource,
  mediaType: MediaType | null
): { compatible: boolean; reason?: string } {
  // Grids, sprites and packages cannot be sent to any tool
  if (mediaType === 'grid') {
    return { compatible: false, reason: 'Grids cannot be sent to tools' }
  }
  if (mediaType === 'sprite') {
    return { compatible: false, reason: 'Sprites cannot be sent to tools' }
  }
  if (mediaType === 'package') {
    return { compatible: false, reason: 'Packages cannot be sent to tools' }
  }

  // Sets default to image inputs; caller resolves the real content type when known.
  const target: 'image' | 'video' | 'audio' | null =
    mediaType === 'image' || mediaType === 'set' ? 'image'
    : mediaType === 'video' ? 'video'
    : mediaType === 'audio' ? 'audio'
    : null
  if (!target) {
    const label = mediaType || 'this type'
    return { compatible: false, reason: `No tools support ${label} input` }
  }

  const reason = `Tool does not accept ${target} input`

  const toolTaskTypes = tool.task_types?.length ? tool.task_types : (tool.task_type ? [tool.task_type] : [])
  const transformTaskTypes = toolTaskTypes.filter(tt => TASK_INPUT_MEDIA[tt])
  if (transformTaskTypes.length === 0) {
    return { compatible: false, reason }
  }

  // Per-tool override (audio input is optional per-tool, a video-only filter, etc.)
  // wins; otherwise the union of the transform tasks' default accepted media.
  const declared = getToolDeclaredAcceptMedia(tool)
  const accepted = declared ?? new Set(transformTaskTypes.flatMap(tt => TASK_INPUT_MEDIA[tt]))

  // Frame-grab bridge: a video can go anywhere an image is accepted. Audio has no
  // cross-media bridge — it only goes to tools with a declared audio input.
  const ok = target === 'audio' ? accepted.has('audio')
    : target === 'image' ? accepted.has('image')
    : (accepted.has('video') || accepted.has('image'))
  if (!ok) {
    return { compatible: false, reason }
  }

  return { compatible: true }
}

/**
 * Get the SVG path for a task type icon
 */
export function getTaskTypeIconPath(taskType: string): string {
  return TASK_TYPE_ICON_PATHS[taskType] || DEFAULT_TASK_TYPE_ICON_PATH
}

/**
 * Get the human-readable label for a task type
 */
export function formatTaskTypeLabel(taskType: string): string {
  if (TASK_TYPE_LABELS[taskType]) return TASK_TYPE_LABELS[taskType]
  return taskType
    .split(/[-_]+/)
    .filter(Boolean)
    .map((part, i) => (i === 0 ? part.charAt(0).toUpperCase() + part.slice(1) : part))
    .join(' ')
}

export function formatTaskTypeAction(taskType: string): string {
  return TASK_TYPE_ACTIONS[taskType] || formatTaskTypeLabel(taskType)
}

/**
 * Create a Vue component that renders a task type icon as SVG
 * Useful for dynamic component rendering with :is
 *
 * @param taskType - The task type key
 * @param strokeColor - The stroke color (can be 'currentColor' or a gradient URL)
 */
export function createTaskTypeIconComponent(taskType: string, strokeColor: string = 'currentColor') {
  const pathData = getTaskTypeIconPath(taskType)

  return {
    render() {
      return h('svg', {
        fill: 'none',
        viewBox: '0 0 24 24',
        'stroke-width': '2',
        stroke: strokeColor,
        overflow: 'visible'
      }, [
        h('path', {
          'stroke-linecap': 'round',
          'stroke-linejoin': 'round',
          d: pathData
        })
      ])
    }
  }
}
