/**
 * Output-size policy for tools with width/height (freeform or a fixed list).
 *
 * A tool always remembers a fixed shape (ratio) and size (megapixels, or a
 * short-edge tier for list-constrained tools). On top of that, each axis may
 * follow the first input image. Following only bites while an image is
 * present, so with no images an all-in-one model behaves as a plain
 * text-to-image tool showing its fixed values.
 *
 * `resolveResolution` is the single place that turns (policy, image, schema)
 * into concrete width/height. ToolView, the flow form, chain steps and tool
 * hops all go through it so the same inputs always give the same answer.
 */
import { detectResolutionControls, snapDimsToGrid } from './resolutionControls.ts'
import {
  cropLevels, cropWaste, editLevels, envelopeFromSchema, fitEnvelope, levelByTier, planEdit, planFinalSize, planJob,
  type Pair, type SizeLevel,
} from './sizing.ts'

/**
 * One "megapixel" here is 1024×1024, the unit models are described in:
 * 1024² is 1MP, 2048² is 4MP. Slider ticks and labels use it throughout.
 */
export const MP_UNIT = 1024 * 1024

export const RATIO_CHOICES = ['9:16', '2:3', '3:4', '4:5', '1:1', '5:4', '4:3', '3:2', '16:9', '21:9'] as const

export interface ResolutionPolicy {
  /** 'W:H'. Either one of RATIO_CHOICES or a reduced custom ratio from typed dims. */
  ratio: string
  /** Megapixel budget for freeform tools. */
  mp: number
  /** Short edge in px for list-constrained tools (480 → "480p"). */
  tier: number
  /** Shape follows the first input image while one is present. */
  followShape: boolean
  /** Size follows the first input image while one is present. */
  followSize: boolean
}

export interface ImageDims {
  width: number
  height: number
  name?: string
}

export interface ResolvedResolution {
  /** Size to request: the target the job is planned from. */
  width: number
  height: number
  /** Size of the finished image (after any crop). Shown to the user. */
  output: Pair
  /** Display label for the shape ('3:4', or '~3:4' when only close). */
  ratioLabel: string
  /** Chip that should light up, if any ratio choice is within tolerance. */
  ratioChoice: string | null
  mp: number
  /** Short edge of the chosen pair (list tools). */
  tier: number | null
  shapeFromImage: boolean
  sizeFromImage: boolean
  /** Set when a fixed ratio disagrees with the image, so the input gets cropped. */
  cropWarning: string | null
  /** True when the remembered tier isn't offered at this ratio and a neighbour was used. */
  tierMissing: boolean
}

export interface TierGroup {
  ratio: string
  ratioValue: number
  /** Pairs sorted by area ascending. */
  pairs: [number, number][]
}

type SchemaProps = Record<string, any> | null | undefined

export interface ResolveOptions {
  /**
   * The job is an image planned by the shared sizing rules (the backend queue
   * plans it from the target and the frame). List tools then offer shapes a
   * minor crop can serve and size levels per shape, and the output is the
   * planned final size. Video keeps the model's native pairs.
   */
  planned?: boolean
}

export function ratioValue(ratio: string): number {
  const [a, b] = ratio.split(':').map(Number)
  if (!a || !b) return 1
  return a / b
}

function gcd(a: number, b: number): number {
  while (b) { ;[a, b] = [b, a % b] }
  return a
}

/** Reduced 'W:H' for arbitrary dims, e.g. 1216×1344 → '19:21'. */
export function customRatio(width: number, height: number): string {
  const g = gcd(Math.round(width), Math.round(height)) || 1
  return `${Math.round(width) / g}:${Math.round(height) / g}`
}

/** Nearest of `choices` to width/height by log-ratio distance. */
export function nearestRatio(width: number, height: number, choices: readonly string[] = RATIO_CHOICES): string {
  let best = choices[0]
  let bestDist = Infinity
  const target = Math.log(width / height)
  for (const c of choices) {
    const d = Math.abs(Math.log(ratioValue(c)) - target)
    if (d < bestDist) { bestDist = d; best = c }
  }
  return best
}

/** Ratio choice within ~4% of width/height, or null. */
export function matchingRatio(width: number, height: number, choices: readonly string[] = RATIO_CHOICES): string | null {
  const near = nearestRatio(width, height, choices)
  const d = Math.abs(Math.log(ratioValue(near)) - Math.log(width / height))
  return d < 0.04 ? near : null
}

export function formatMegapixels(mp: number): string {
  if (!Number.isFinite(mp) || mp <= 0) return '0MP'
  const s = mp < 1 ? mp.toFixed(2) : mp.toFixed(1)
  return `${s.replace(/\.?0+$/, '')}MP`
}

export function formatTier(shortEdge: number): string {
  return `${shortEdge}p`
}

/** Group a tool's allowed pairs by ratio, tallest first, pairs by area. */
export function tierGroups(allowed: [number, number][]): TierGroup[] {
  const groups = new Map<string, TierGroup>()
  for (const [w, h] of allowed) {
    // Group under the nearest common ratio when it's reasonably close (~12%),
    // so 3168×1296 sits with 21:9 instead of getting its own '22:9' tile.
    const near = nearestRatio(w, h)
    const dist = Math.abs(Math.log(ratioValue(near)) - Math.log(w / h))
    const label = dist < 0.12 ? near : customRatio(w, h)
    let g = groups.get(label)
    if (!g) { g = { ratio: label, ratioValue: ratioValue(label), pairs: [] }; groups.set(label, g) }
    g.pairs.push([w, h])
  }
  for (const g of groups.values()) g.pairs.sort((a, b) => a[0] * a[1] - b[0] * b[1])
  return [...groups.values()].sort((a, b) => a.ratioValue - b.ratioValue)
}

function nearestGroup(groups: TierGroup[], width: number, height: number): TierGroup {
  const label = nearestRatio(width, height, groups.map(g => g.ratio))
  return groups.find(g => g.ratio === label) ?? groups[0]
}

function pairByTier(group: TierGroup, tier: number): { pair: [number, number]; exact: boolean } {
  let best = group.pairs[0]
  let bestDist = Infinity
  for (const p of group.pairs) {
    const d = Math.abs(Math.min(p[0], p[1]) - tier)
    if (d < bestDist) { bestDist = d; best = p }
  }
  return { pair: best, exact: bestDist === 0 }
}

function pairByArea(group: TierGroup, area: number): [number, number] {
  let best = group.pairs[0]
  let bestDist = Infinity
  for (const p of group.pairs) {
    const d = Math.abs(p[0] * p[1] - area)
    if (d < bestDist) { bestDist = d; best = p }
  }
  return best
}

/**
 * Megapixel range the tool can actually reach at `ratio`, from the schema's
 * per-axis minimum/maximum. A 2048-per-axis tool tops out at 3MP for 4:3
 * and 4MP for 1:1. The normal slider range may be smaller than this.
 */
export function megapixelBounds(props: SchemaProps, ratio: number): { min: number; max: number } {
  const p = props || {}
  const maxW = Number(p.width?.maximum) || 4096
  const maxH = Number(p.height?.maximum ?? p.width?.maximum) || 4096
  const minW = Number(p.width?.minimum) || 256
  const minH = Number(p.height?.minimum ?? p.width?.minimum) || 256
  const r = ratio > 0 ? ratio : 1
  const hiW = Math.min(maxW, maxH * r)
  const hiH = Math.min(maxH, maxW / r)
  const loW = Math.max(minW, minH * r)
  const loH = Math.max(minH, minW / r)
  const env = envelopeFromSchema(p)
  const max = Math.min((hiW * hiH), env?.maxPixels ?? Infinity) / MP_UNIT
  const min = Math.min(Math.max(loW * loH, env?.minPixels ?? 0) / MP_UNIT, max)
  return { min, max }
}

export function dimsForMegapixels(mp: number, ratio: number, props: SchemaProps): { width: number; height: number } {
  const h = Math.sqrt((mp * MP_UNIT) / ratio)
  const w = h * ratio
  const fitted = fitDeclaredBounds(props, w, h)
  return snapDimsToGrid(withDefaultStep(props), fitted.width, fitted.height)
}

/** UI fallback ranges are not execution limits for providers that omit bounds. */
function fitDeclaredBounds(props: SchemaProps, width: number, height: number): ImageDims {
  const w = props?.width
  const h = props?.height ?? w
  const low = Math.max((Number(w?.minimum) || 0) / width, (Number(h?.minimum) || 0) / height)
  const high = Math.min((Number(w?.maximum) || Infinity) / width, (Number(h?.maximum) || Infinity) / height)
  const scale = Math.min(high, Math.max(low, 1))
  return { width: width * scale, height: height * scale }
}

/** Normal slider range, separate from accepted dimensions. Missing hints preserve provider limits. */
export function megapixelSliderBounds(props: SchemaProps, ratio: number): { min: number; max: number } {
  const bounds = megapixelBounds(props, ratio)
  const pixels = Number(props?.width?.['x-resolution-slider-max-pixels'])
  const max = Number.isFinite(pixels) && pixels > 0
    ? Math.max(bounds.min, Math.min(bounds.max, pixels / MP_UNIT)) : bounds.max
  return { min: Math.min(Math.max(bounds.min, 0.1), max), max }
}

/** Freeform tools without an explicit step still want sensible rounding. */
function withDefaultStep(props: SchemaProps): Record<string, any> {
  const p = props || {}
  const fix = (axis: any) => (axis && axis['x-step']) ? axis : { ...(axis || {}), 'x-step': Number(axis?.multipleOf) || 16 }
  return { ...p, width: fix(p.width), height: fix(p.height) }
}

function ratioPair(ratio: string): Pair {
  const [a, b] = ratio.split(':').map(Number)
  return a > 0 && b > 0 ? [a, b] : [1, 1]
}

/**
 * Shapes a fixed-size tool can make: its native shapes, plus the common
 * shapes a minor crop (at most 10% thrown away) can serve. Narrowest first.
 */
export function plannedShapes(allowed: [number, number][]): string[] {
  const shapes = new Map<string, number>()
  for (const g of tierGroups(allowed)) shapes.set(g.ratio, g.ratioValue)
  for (const r of RATIO_CHOICES) {
    if (shapes.has(r)) continue
    const [a, b] = ratioPair(r)
    if (allowed.some(p => cropWaste(p, a, b) <= 0.10 + 1e-12)) shapes.set(r, ratioValue(r))
  }
  return [...shapes.entries()].sort((x, y) => x[1] - y[1]).map(([r]) => r)
}

/** Shapes a size picker offers for a tool (envelope tools only those inside their aspect bounds). */
export function shapeChoices(props: SchemaProps, planned: boolean): readonly string[] {
  const allowed = detectResolutionControls(props).allowedDimensions
  if (allowed && allowed.length) return planned ? plannedShapes(allowed) : tierGroups(allowed).map(g => g.ratio)
  const env = envelopeFromSchema(props)
  if (!env) return RATIO_CHOICES
  const inside = RATIO_CHOICES.filter(r => ratioValue(r) >= env.minAspect - 1e-9 && ratioValue(r) <= env.maxAspect + 1e-9)
  return inside.length ? inside : RATIO_CHOICES
}

/**
 * Sizes offered at the resolved shape for a planned list tool, smallest
 * first: edit sizes when the image is the frame, else crop sizes.
 */
export function plannedLevels(policy: ResolutionPolicy, image: ImageDims | null, props: SchemaProps): SizeLevel[] {
  const allowed = detectResolutionControls(props).allowedDimensions
  if (!allowed || !allowed.length) return []
  const hasImage = !!(image && image.width > 0 && image.height > 0)
  if (policy.followShape && hasImage) return editLevels(allowed, Math.round(image!.width), Math.round(image!.height))
  return shapeLevels(allowed, plannedRatio(policy.ratio, allowed))
}

/**
 * Sizes for a shape. Native shapes are labelled with their nearest common
 * ratio, so a native pair that is only near the shape is cropped to it too.
 */
function shapeLevels(allowed: [number, number][], ratio: string): SizeLevel[] {
  return cropLevels(allowed, ...ratioPair(ratio))
}

/** The policy's shape when a list tool can make it, else the nearest shape it can. */
function plannedRatio(ratio: string, allowed: [number, number][]): string {
  const shapes = plannedShapes(allowed)
  if (shapes.includes(ratio) || cropLevels(allowed, ...ratioPair(ratio)).length) return ratio
  return nearestRatio(...ratioPair(ratio), shapes)
}

function resolvePlannedList(policy: ResolutionPolicy, image: ImageDims | null, allowed: [number, number][], hasImage: boolean): ResolvedResolution {
  const shapeFromImage = policy.followShape && hasImage
  const sizeFromImage = policy.followSize && hasImage
  let level: SizeLevel | null
  let ratioLabel: string
  let ratioChoice: string | null
  if (shapeFromImage) {
    const iw = Math.round(image!.width), ih = Math.round(image!.height)
    if (sizeFromImage) {
      const plan = planEdit(allowed, iw, ih)
      level = { target: [iw, ih], request: plan.request, final: planFinalSize(plan) }
    } else {
      level = levelByTier(editLevels(allowed, iw, ih), policy.tier)
    }
    ratioChoice = matchingRatio(iw, ih)
    ratioLabel = ratioChoice ?? `~${nearestRatio(iw, ih)}`
  } else {
    const ratio = plannedRatio(policy.ratio, allowed)
    const levels = shapeLevels(allowed, ratio)
    if (sizeFromImage) {
      const area = image!.width * image!.height
      level = levels.reduce<SizeLevel | null>((best, l) => !best
        || Math.abs(Math.log(l.final[0] * l.final[1] / area)) < Math.abs(Math.log(best.final[0] * best.final[1] / area)) ? l : best, null)
    } else {
      level = levelByTier(levels, policy.tier)
    }
    ratioLabel = ratio
    ratioChoice = plannedShapes(allowed).includes(ratio) ? ratio : null
  }
  const target = level?.target ?? allowed[0]
  const output = level?.final ?? allowed[0]
  return {
    width: target[0],
    height: target[1],
    output: [output[0], output[1]],
    ratioLabel,
    ratioChoice,
    mp: (output[0] * output[1]) / MP_UNIT,
    tier: Math.min(output[0], output[1]),
    shapeFromImage,
    sizeFromImage,
    cropWarning: null,
    tierMissing: false,
  }
}

/**
 * Turn a policy into concrete dimensions.
 * `image` is the first input image (or start frame), or null.
 */
export function resolveResolution(policy: ResolutionPolicy, image: ImageDims | null, props: SchemaProps, options: ResolveOptions = {}): ResolvedResolution {
  const allowed = detectResolutionControls(props).allowedDimensions
  const hasImage = !!(image && image.width > 0 && image.height > 0)
  const shapeFromImage = policy.followShape && hasImage
  const sizeFromImage = policy.followSize && hasImage

  if (allowed && allowed.length && options.planned) return resolvePlannedList(policy, image, allowed, hasImage)

  if (allowed && allowed.length) {
    const groups = tierGroups(allowed)
    const group = shapeFromImage
      ? nearestGroup(groups, image!.width, image!.height)
      : (groups.find(g => g.ratio === policy.ratio) ?? nearestGroup(groups, ratioValue(policy.ratio), 1))
    let pair: [number, number]
    let tierMissing = false
    if (sizeFromImage) {
      pair = pairByArea(group, image!.width * image!.height)
    } else {
      const r = pairByTier(group, policy.tier)
      pair = r.pair
      tierMissing = !r.exact
    }
    return {
      width: pair[0],
      height: pair[1],
      output: [pair[0], pair[1]],
      ratioLabel: group.ratio,
      ratioChoice: group.ratio,
      mp: (pair[0] * pair[1]) / MP_UNIT,
      tier: Math.min(pair[0], pair[1]),
      shapeFromImage,
      sizeFromImage,
      cropWarning: cropWarning(hasImage && !shapeFromImage ? image : null, group.ratioValue, group.ratio),
      tierMissing,
    }
  }

  // Freeform
  let width: number
  let height: number
  let rv: number
  if (shapeFromImage) {
    rv = image!.width / image!.height
  } else {
    rv = ratioValue(policy.ratio)
  }
  if (shapeFromImage && sizeFromImage) {
    const fitted = fitDeclaredBounds(props, image!.width, image!.height)
    ;({ width, height } = snapDimsToGrid(props, fitted.width, fitted.height))
  } else {
    const mp = sizeFromImage ? (image!.width * image!.height) / MP_UNIT : policy.mp
    ;({ width, height } = dimsForMegapixels(mp, rv, props))
  }
  // Envelope tools: the request is the target brought inside the envelope.
  // Only a clamped shape changes the output, which is then cropped back.
  let output: Pair = [width, height]
  const env = envelopeFromSchema(props)
  if (env) {
    const fit = fitEnvelope(env, width, height)
    if (!fit.aspectClamped) {
      width = fit.width; height = fit.height
      output = [width, height]
    } else {
      const frame: Pair | null = shapeFromImage ? [Math.round(image!.width), Math.round(image!.height)] : null
      output = planFinalSize(planJob([Math.round(width), Math.round(height)], frame, null, env)!)
    }
  }
  const choice = matchingRatio(width, height)
  return {
    width,
    height,
    output,
    ratioLabel: choice ?? `~${nearestRatio(width, height)}`,
    ratioChoice: choice,
    mp: (width * height) / MP_UNIT,
    tier: null,
    shapeFromImage,
    sizeFromImage,
    cropWarning: cropWarning(hasImage && !shapeFromImage ? image : null, rv, choice ?? policy.ratio),
    tierMissing: false,
  }
}

function cropWarning(image: ImageDims | null, ratio: number, label: string): string | null {
  if (!image) return null
  const d = Math.abs(Math.log(image.width / image.height) - Math.log(ratio))
  if (d < 0.08) return null
  const imgLabel = matchingRatio(image.width, image.height) ?? `~${nearestRatio(image.width, image.height)}`
  return `The reference image is ${imgLabel} and will be cropped to ${label}`
}

/** Default policy for a tool: its schema default size, following the image if it takes one. */
export function defaultResolutionPolicy(props: SchemaProps, hasImageInput: boolean): ResolutionPolicy {
  const p = props || {}
  const allowed = detectResolutionControls(p).allowedDimensions
  let w = Number(p.width?.default) || 0
  let h = Number(p.height?.default) || 0
  if (allowed && allowed.length) {
    if (!allowed.some(([aw, ah]) => aw === w && ah === h)) {
      // Prefer the most square pair, like the old picker did.
      let best = allowed[0]
      let bestDiff = Infinity
      for (const pair of allowed) {
        const diff = Math.abs(Math.log(pair[0] / pair[1]))
        if (diff < bestDiff) { bestDiff = diff; best = pair }
      }
      ;[w, h] = best
    }
  } else if (!w || !h) {
    w = 1024; h = 1024
  }
  return {
    ratio: matchingRatio(w, h) ?? customRatio(w, h),
    mp: roundMp((w * h) / MP_UNIT),
    tier: Math.min(w, h),
    followShape: hasImageInput,
    // Video (list) tools keep their own size; image tools match the image.
    followSize: hasImageInput && !(allowed && allowed.length),
  }
}

/** Megapixel values the size slider snaps to. */
const MP_DETENTS = [1, 2, 4, 8, 16, 32] as const

/**
 * Snap a log2 slider position to a nearby detent inside [lo, hi] so round
 * sizes are easy to hit by drag. The catch zone is a fixed share of the
 * track so it feels the same on short and long ranges.
 */
export function snapMpDetent(log2Mp: number, lo: number, hi: number): number {
  const zone = Math.max(0.03, (hi - lo) * 0.03)
  for (const mp of MP_DETENTS) {
    const d = Math.log2(mp)
    if (d >= lo && d <= hi && Math.abs(log2Mp - d) <= zone) return mp
  }
  return Math.pow(2, log2Mp)
}

export function roundMp(mp: number): number {
  return Number(mp.toFixed(3))
}

/** Adopt concrete dims (typed, preset, remix) as the fixed values. Never touches follow flags. */
export function policyWithDims(policy: ResolutionPolicy, width: number, height: number): ResolutionPolicy {
  return {
    ...policy,
    ratio: customRatio(width, height),
    mp: roundMp((width * height) / MP_UNIT),
    tier: Math.min(width, height),
  }
}

/** What a hop carries: shape travels with the work, size stays with the tool. */
export interface CarriedSizePolicy {
  ratio: string
  followShape: boolean
}

export function carriedPolicy(policy: ResolutionPolicy, resolved: ResolvedResolution): CarriedSizePolicy {
  return {
    // A followed shape resolves to the concrete ratio so a t2i target can use it.
    ratio: resolved.ratioChoice ?? policy.ratio,
    followShape: policy.followShape,
  }
}

/**
 * Apply a carried policy to the target tool's remembered policy.
 * If the target matches image size, shape follows the image too: going into an
 * editor is always pixel for pixel.
 */
export function applyCarriedPolicy(target: ResolutionPolicy, carried: CarriedSizePolicy | null | undefined, hasImageInput: boolean): ResolutionPolicy {
  if (!carried || typeof carried.ratio !== 'string') return target
  const followShape = hasImageInput && (carried.followShape || target.followSize)
  return { ...target, ratio: carried.ratio, followShape }
}

/** Migrate the pre-policy lock flags (lockSize / lockArea) to a policy. */
export function policyFromLegacyLocks(base: ResolutionPolicy, lockSize: boolean, lockArea: boolean): ResolutionPolicy {
  if (lockSize) return { ...base, followShape: false, followSize: false }
  if (lockArea) return { ...base, followShape: true, followSize: false }
  return base
}

export function isResolutionPolicy(v: any): v is ResolutionPolicy {
  return !!v && typeof v === 'object' && typeof v.ratio === 'string' && typeof v.mp === 'number'
    && typeof v.tier === 'number' && typeof v.followShape === 'boolean' && typeof v.followSize === 'boolean'
}
