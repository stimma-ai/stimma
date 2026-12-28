/**
 * A contact sheet's HTML, made safe and native.
 *
 * 1. <style> blocks come out and are nested under this sheet's own scope, so
 *    the agent's CSS can style the sheet and nothing else in the app.
 * 2. The rest is sanitized: no scripts, handlers, frames or external loads.
 * 3. The DOM becomes VNodes. Kit elements (stimma-*) become live components;
 *    every other element renders as itself.
 */
import DOMPurify from 'dompurify'
import { h, type Component, type VNode } from 'vue'

export const KIT_TAGS = [
  'stimma-section', 'stimma-media-group', 'stimma-media', 'stimma-columns', 'stimma-column',
  'stimma-compare', 'stimma-check', 'stimma-choice', 'stimma-option', 'stimma-rating', 'stimma-field',
  'stimma-review',
]

const KIT_ATTRS = [
  'ref', 'caption', 'label', 'note', 'collapsible', 'collapsed', 'layout', 'size', 'aspect',
  'for', 'value', 'a', 'b', 'placeholder', 'multiple', 'rating', 'labels',
]

export interface SheetMember {
  media_id: number
  asset_id: number | null
  file_hash: string
  file_path?: string
  file_format: string
  width: number | null
  height: number | null
  duration?: number | null
  has_alpha?: boolean | null
}

export interface SheetContent {
  type: 'contact_sheet'
  title: string | null
  asset_id: number | null
  revision_id: number | null
  revision_number: number | null
  html: string
  members: Record<string, SheetMember | null>
}

export interface SheetMediaEntry {
  /** Component id of the first tile showing this media. */
  id: string
  ref: string
  mediaId: number
  caption: string
  section: string
}

export function mediaIdOfRef(ref: string | null | undefined): number | null {
  const match = /^(?:media:)?(\d+)$/.exec((ref || '').trim())
  return match ? Number(match[1]) : null
}

// Anything that makes the browser fetch something.
const LOADS_RESOURCE = /\b(?:url|image-set|-webkit-image-set|image|element|cross-fade|src)\s*\(/i
// Functions a custom property may hold. Its value is substituted into other
// properties later, so it must not be able to spell anything else.
const SAFE_FUNCTIONS = new Set([
  'rgb', 'rgba', 'hsl', 'hsla', 'hwb', 'lab', 'lch', 'oklab', 'oklch', 'color', 'color-mix',
  'calc', 'min', 'max', 'clamp', 'var',
])

/** A custom property value is plain data: no escapes, no url, only safe functions. */
function isSafeCustomValue(value: string): boolean {
  if (value.includes('\\') || /url/i.test(value)) return false
  const opens = value.match(/[a-z-]*\(/gi) || []
  return opens.every(open => SAFE_FUNCTIONS.has(open.slice(0, -1).toLowerCase()))
}

/**
 * Drop every declaration that could load a resource. CSSOM gives values back
 * decoded, except custom properties and strings, which keep their escapes, so
 * those must prove they are plain data.
 */
function stripResources(style: CSSStyleDeclaration) {
  for (let i = style.length - 1; i >= 0; i--) {
    const name = style[i]
    const value = style.getPropertyValue(name)
    const unsafe = name.startsWith('--')
      ? !isSafeCustomValue(value)
      : LOADS_RESOURCE.test(value) || (value.includes('\\') && name !== 'content' && name !== 'quotes')
    if (unsafe) style.removeProperty(name)
  }
}

function flatRules(rules: CSSRuleList, out: string[], keyframes: string[], nested = false) {
  for (const rule of Array.from(rules)) {
    if (rule instanceof CSSStyleRule) {
      // Nested rules are dropped: a sheet rule is flat.
      if (rule.cssRules?.length) continue
      stripResources(rule.style)
      if (rule.style.cssText) out.push(`${rule.selectorText} { ${rule.style.cssText} }`)
    } else if (rule instanceof CSSMediaRule || rule instanceof CSSSupportsRule) {
      const inner: string[] = []
      flatRules(rule.cssRules, inner, keyframes, true)
      if (inner.length) out.push(`@${rule instanceof CSSMediaRule ? 'media' : 'supports'} ${rule.conditionText} {\n${inner.join('\n')}\n}`)
    } else if (rule instanceof CSSKeyframesRule) {
      // Keyframes can't sit inside @scope, so only top-level ones are kept:
      // one inside @media or @supports would lose its condition.
      if (!nested && !LOADS_RESOURCE.test(rule.cssText) && !rule.cssText.includes('\\')) keyframes.push(rule.cssText)
    }
    // @import, @font-face, @page, @layer, @namespace and the rest are dropped.
  }
}

/**
 * The agent's CSS, parsed by the browser and confined to the sheet with
 * @scope: whatever a selector says, it can only match inside the sheet's
 * element. A browser without @scope ignores the block, so it fails closed.
 * Nothing in it loads a resource.
 */
export function scopeCss(css: string, scope: string): string {
  if (!css.trim() || typeof CSSStyleSheet === 'undefined') return ''
  const sheet = new CSSStyleSheet()
  try {
    sheet.replaceSync(css.replace(/@import[^;]*;?/gi, ''))
  } catch {
    return ''
  }
  const rules: string[] = []
  const keyframes: string[] = []
  flatRules(sheet.cssRules, rules, keyframes)
  const scoped = rules.length ? `@scope (${scope}) {\n${rules.join('\n')}\n}` : ''
  return [...keyframes, scoped].filter(Boolean).join('\n')
}

export interface ParsedSheet {
  root: HTMLElement
  css: string
}

export function parseSheet(html: string, scope: string): ParsedSheet {
  const styles: string[] = []
  const body = (html || '').replace(/<style[^>]*>([\s\S]*?)<\/style>/gi, (_match, css) => {
    styles.push(css)
    return ''
  })
  const clean = DOMPurify.sanitize(body, {
    ADD_TAGS: KIT_TAGS,
    ADD_ATTR: KIT_ATTRS,
    // Refs look like URLs with an unknown scheme (media:12); keep them.
    ADD_URI_SAFE_ATTR: ['ref', 'a', 'b'],
    FORBID_TAGS: ['script', 'iframe', 'object', 'embed', 'link', 'meta', 'base', 'form', 'style'],
    FORBID_ATTR: ['srcdoc'],
    CUSTOM_ELEMENT_HANDLING: {
      tagNameCheck: /^stimma-/,
      attributeNameCheck: /^[a-z][a-z0-9-]*$/,
      allowCustomizedBuiltInElements: false,
    },
  }) as string
  const doc = new DOMParser().parseFromString(`<body>${clean}</body>`, 'text/html')
  // Tags that hold nothing, left open or written <like-this/>, take in everything
  // after them. What they took in goes back to where it was written.
  doc.body.querySelectorAll('stimma-review, stimma-media, stimma-compare, stimma-rating, stimma-field').forEach(el => {
    if (el.firstElementChild) el.after(...Array.from(el.childNodes))
  })
  // External pictures and links never load in a sheet.
  doc.body.querySelectorAll('[src], [srcset]').forEach(el => {
    const src = el.getAttribute('src') || ''
    if (/^(?:https?:)?\/\//i.test(src)) el.removeAttribute('src')
    el.removeAttribute('srcset')
  })
  doc.body.querySelectorAll<HTMLElement>('[style]').forEach(el => {
    stripResources(el.style)
    if (el.style.cssText) el.setAttribute('style', el.style.cssText)
    else el.removeAttribute('style')
  })
  doc.body.querySelectorAll('a[href]').forEach(el => {
    el.setAttribute('target', '_blank')
    el.setAttribute('rel', 'noopener noreferrer')
  })
  return { root: doc.body, css: styles.map(css => scopeCss(css, scope)).filter(Boolean).join('\n') }
}

/**
 * Every distinct media in reading order: what the sheet's slideshow walks.
 * Collapsed sections are folded away (older rounds, set-aside work), so they
 * stay out unless `include` names one of their tiles.
 */
export function sheetMediaList(root: HTMLElement, include?: string | null, all = false): SheetMediaEntry[] {
  const seen = new Set<number>()
  const out: SheetMediaEntry[] = []
  const opened = include ? root.querySelector(`[id="${CSS.escape(include)}"]`)?.closest('stimma-section[collapsed]') : null
  root.querySelectorAll('stimma-media').forEach(el => {
    const folded = el.closest('stimma-section[collapsed]')
    if (!all && folded && folded !== opened) return
    const ref = el.getAttribute('ref') || ''
    const mediaId = mediaIdOfRef(ref)
    if (mediaId == null || seen.has(mediaId)) return
    seen.add(mediaId)
    out.push({
      id: el.id,
      ref,
      mediaId,
      caption: el.getAttribute('caption') || '',
      section: el.closest('stimma-section')?.getAttribute('label') || '',
    })
  })
  return out
}

/**
 * Where a picture's review lives when the slideshow shows it: the first tile
 * (a media or a comparison's after side) showing that media, else its entry.
 */
export function pictureAnchor(root: Element | null, entry: SheetMediaEntry | null): string {
  if (!entry) return ''
  const tile = root ? Array.from(root.querySelectorAll('stimma-media, stimma-compare'))
    .find(el => el.id && mediaIdOfRef(el.getAttribute('ref') || el.getAttribute('b')) === entry.mediaId) : null
  return tile?.id || entry.id || ''
}

function attrsOf(el: Element): Record<string, string | boolean> {
  const out: Record<string, string | boolean> = {}
  for (const attr of Array.from(el.attributes)) out[attr.name] = attr.value === '' ? true : attr.value
  return out
}

export function sheetToVNodes(nodes: Node[], components: Record<string, Component>): Array<VNode | string> {
  const out: Array<VNode | string> = []
  nodes.forEach((node, index) => {
    if (node.nodeType === Node.TEXT_NODE) {
      out.push(node.textContent || '')
      return
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return
    const el = node as Element
    const tag = el.tagName.toLowerCase()
    const attrs = attrsOf(el)
    const component = components[tag]
    if (component) {
      const { id, class: cls, style, ...rest } = attrs
      out.push(h(component, { key: (id as string) || `${tag}-${index}`, kid: id || undefined, class: cls, style, at: rest, node: el },
        { default: () => sheetToVNodes(Array.from(el.childNodes), components) }))
    } else if (tag.startsWith('stimma-')) {
      // Unknown kit names render their children, never an unknown element.
      out.push(...sheetToVNodes(Array.from(el.childNodes), components))
    } else {
      out.push(h(tag, attrs, sheetToVNodes(Array.from(el.childNodes), components)))
    }
  })
  return out
}
