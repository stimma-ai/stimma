/**
 * Output sizing for models with a fixed size list or a size envelope.
 *
 * These rules decide which native size to request from a model and how to
 * shape the input and output around it. The backend runs the same rules
 * (backend/sizing.py) when it plans a job; both implementations are checked
 * against the shared vectors in tests/fixtures/sizingVectors.json, so a rule
 * change must land in both places at once.
 *
 * Principles: never resample model output (cropping is the only output
 * operation), keep the edit base's pixels aligned, keep the user's shape, and
 * never request a bigger price tier just to crop it away.
 */

/**
 * Desktop-only job parameter: `{ target: [w, h], frame: boolean }`. The user's
 * target size (not a native pair) and whether input_images[0] is the edit
 * base. The backend queue plans the native request from it and strips it
 * before the provider call.
 */
export const SIZING_PARAM = '_size_request'

export type Pair = [number, number]

export interface Rect {
  x: number
  y: number
  width: number
  height: number
}

export interface CropPlan {
  /** Native size to request. */
  request: Pair
  /** Center crop of the output, or null when the output is used as-is. */
  crop: Rect | null
}

export type EditPlan =
  | { request: Pair; mode: 'trim'; sourceCrop: Rect | null; outputCrop: null }
  | { request: Pair; mode: 'pad'; content: Rect; outputCrop: Rect }

/** Size envelope advertised on the width property (x-min/max-pixels, x-min/max-aspect). */
export interface Envelope {
  minPixels: number
  maxPixels: number
  /** width / height bounds */
  minAspect: number
  maxAspect: number
  minWidth: number
  maxWidth: number
  minHeight: number
  maxHeight: number
  step: number
}

export interface EnvelopeFit {
  width: number
  height: number
  /** The requested shape was outside the aspect bounds. */
  aspectClamped: boolean
}

const EPS = 1e-12

const lr = (w: number, h: number) => Math.log(w / h)
const same = (p: Pair, w: number, h: number) => p[0] === w && p[1] === h

/** Nearest listed pair by shape first, then the largest size that does not overshoot. */
export function nearestAllowed(list: Pair[], w: number, h: number): Pair {
  const hit = list.find(p => same(p, w, h))
  if (hit) return [hit[0], hit[1]]
  const t = lr(w, h)
  const d = (p: Pair) => Math.abs(lr(p[0], p[1]) - t)
  const best = Math.min(...list.map(d))
  const band = list.filter(p => d(p) <= best + 0.02)
  const area = w * h
  let pick: Pair | null = null
  for (const p of band) {
    if (p[0] * p[1] <= 1.05 * area && (!pick || p[0] * p[1] > pick[0] * pick[1])) pick = p
  }
  if (!pick) {
    for (const p of band) {
      if (!pick || p[0] * p[1] < pick[0] * pick[1]) pick = p
    }
  }
  return [pick![0], pick![1]]
}

/** Largest tw:th rectangle centered inside pw×ph, rounded to whole pixels. */
export function cropTo(pw: number, ph: number, tw: number, th: number): Rect {
  const r = tw / th
  let cw: number
  let ch: number
  if (pw / ph > r) {
    ch = ph
    cw = Math.min(pw, Math.round(ph * r))
  } else {
    cw = pw
    ch = Math.min(ph, Math.round(pw / r))
  }
  return { x: Math.floor((pw - cw) / 2), y: Math.floor((ph - ch) / 2), width: cw, height: ch }
}

/** No frame: generate at a native pair and center-crop the output to the target shape. */
export function planCrop(list: Pair[], tw: number, th: number): CropPlan {
  if (list.some(p => same(p, tw, th))) return { request: [tw, th], crop: null }
  const c = list.map(p => {
    const r = cropTo(p[0], p[1], tw, th)
    return { p, r, waste: 1 - (r.width * r.height) / (p[0] * p[1]), a: r.width * r.height }
  })
  const minWaste = Math.min(...c.map(x => x.waste))
  const limit = Math.max(0.10, minWaste + 0.02)
  const eligible = c.filter(x => x.waste <= limit + EPS)
  const area = tw * th
  let pick: (typeof c)[number] | null = null
  for (const x of eligible) {
    if (x.a <= 1.05 * area && (!pick || x.a > pick.a)) pick = x
  }
  if (!pick) {
    const minA = Math.min(...eligible.map(x => x.a))
    for (const x of eligible) {
      if (x.a <= 1.25 * minA && (!pick || x.waste < pick.waste - EPS
        || (Math.abs(x.waste - pick.waste) <= EPS && x.a < pick.a))) pick = x
    }
  }
  const p = pick!
  const crop = p.r.width === p.p[0] && p.r.height === p.p[1] ? null : p.r
  return { request: [p.p[0], p.p[1]], crop }
}

/** Fit the entire edit base inside the selected native price tier. */
export function planEdit(list: Pair[], sw: number, sh: number, targetArea?: number | null): EditPlan {
  const k = targetArea ? Math.sqrt(targetArea / (sw * sh)) : 1
  const P = nearestAllowed(list, Math.round(sw * k), Math.round(sh * k))
  return fitFrame(P, sw, sh, false)
}

// Only envelope models may trim. Fixed lists use the same content rectangle
// for input placement and output extraction, including odd padding.
function fitFrame(P: Pair, sw: number, sh: number, allowTrim: boolean): EditPlan {
  const t = cropTo(sw, sh, P[0], P[1])
  const trimmed = 1 - (t.width * t.height) / (sw * sh)
  if (sw * P[1] === sh * P[0] || (allowTrim && trimmed <= 0.10 + EPS)) {
    return { request: P, mode: 'trim', sourceCrop: t.width === sw && t.height === sh ? null : t, outputCrop: null }
  }
  const s = Math.min(P[0] / sw, P[1] / sh)
  const cw = Math.max(1, Math.round(sw * s))
  const ch = Math.max(1, Math.round(sh * s))
  const content = { x: Math.floor((P[0] - cw) / 2), y: Math.floor((P[1] - ch) / 2), width: cw, height: ch }
  return { request: P, mode: 'pad', content, outputCrop: content }
}

/** The size a plan's output ends up at, after any crop. */
export function planFinalSize(plan: CropPlan | EditPlan): Pair {
  const crop = 'mode' in plan ? plan.outputCrop : plan.crop
  return crop ? [crop.width, crop.height] : [plan.request[0], plan.request[1]]
}

type Props = Record<string, any> | null | undefined

/** The envelope a tool advertises on its width property, or null for list/freeform tools. */
export function envelopeFromSchema(props: Props): Envelope | null {
  const w = props?.width
  if (!w || typeof w !== 'object') return null
  const keys = ['x-min-pixels', 'x-max-pixels', 'x-min-aspect', 'x-max-aspect']
  if (!keys.some(k => w[k] != null)) return null
  const h = props?.height ?? w
  const num = (v: any, fallback: number) => (Number.isFinite(Number(v)) && v != null ? Number(v) : fallback)
  return {
    minPixels: num(w['x-min-pixels'], 0),
    maxPixels: num(w['x-max-pixels'], Infinity),
    minAspect: num(w['x-min-aspect'], 0),
    maxAspect: num(w['x-max-aspect'], Infinity),
    minWidth: num(w.minimum, 1),
    maxWidth: num(w.maximum, Infinity),
    minHeight: num(h.minimum, 1),
    maxHeight: num(h.maximum, Infinity),
    step: Math.max(1, num(w['x-step'], 1)),
  }
}

/**
 * Bring a size inside an envelope: scale uniformly into the pixel bounds
 * (keeps shape), clamp the shape into the aspect bounds, fit the per-axis
 * bounds, round to the step, then recheck the bounds after rounding.
 */
export function fitEnvelope(env: Envelope, w: number, h: number): EnvelopeFit {
  let area = w * h
  if (area > env.maxPixels) area = env.maxPixels
  if (area < env.minPixels) area = env.minPixels
  let ratio = w / h
  let aspectClamped = false
  if (ratio > env.maxAspect) { ratio = env.maxAspect; aspectClamped = true }
  if (ratio < env.minAspect) { ratio = env.minAspect; aspectClamped = true }
  let fw = Math.sqrt(area * ratio)
  let fh = fw / ratio
  // Per-axis bounds, keeping the (clamped) shape where the bounds allow it.
  const down = Math.min(1, env.maxWidth / fw, env.maxHeight / fh)
  fw *= down; fh *= down
  const up = Math.max(1, env.minWidth / fw, env.minHeight / fh)
  fw *= up; fh *= up

  // Pick the grid pair that meets every bound at once (axis, area and
  // aspect) and comes closest to the ideal shape, then size.
  const [rw, rh] = gridPair(env, fw, fh, ratio) ?? axisPair(env, fw, fh)
  return { width: rw, height: rh, aspectClamped }
}

/**
 * The step-grid pair inside the envelope closest to fw×fh at the given ratio.
 * Searches widths near the ideal first, then the whole width range. Only
 * division and multiplication feed the comparison, so the backend's copy of
 * this rule picks the same pair.
 */
function gridPair(env: Envelope, fw: number, fh: number, ratio: number): Pair | null {
  const step = env.step
  const area = fw * fh
  // Width range any legal pair can have, from the axis, area and aspect bounds.
  // The tallest legal height is the max height floored to the step grid.
  const hTop = Number.isFinite(env.maxHeight) ? Math.floor(env.maxHeight / step + 1e-9) * step : Infinity
  const wLow = Math.max(env.minWidth, env.minHeight * env.minAspect,
    Number.isFinite(hTop) && hTop > 0 ? env.minPixels / hTop : 0)
  const wCap = Math.min(env.maxWidth, env.maxPixels / Math.max(env.minHeight, 1), env.maxHeight * env.maxAspect)
  const wMin = Math.max(step, Math.ceil(wLow / step - 1e-9) * step)
  const wMax = Number.isFinite(wCap) ? Math.floor(wCap / step + 1e-9) * step : Infinity
  const scan = (from: number, to: number): Pair | null => {
    let best: Pair | null = null
    let bestCost = Infinity
    for (let w = from; w <= to; w += step) {
      const hLo = Math.max(env.minHeight, env.minPixels / w, w / env.maxAspect)
      const hHi = Math.min(env.maxHeight, env.maxPixels / w, w / env.minAspect)
      const lo = Math.ceil(hLo / step - 1e-9) * step
      const hi = Math.floor(hHi / step + 1e-9) * step
      if (lo > hi) continue
      const h = Math.min(hi, Math.max(lo, Math.round(w / ratio / step) * step))
      const cost = Math.abs(w / h / ratio - 1) + 0.25 * Math.abs((w * h) / area - 1)
      if (cost < bestCost) { bestCost = cost; best = [w, h] }
    }
    return best
  }
  const near = scan(Math.max(wMin, Math.floor((fw * 0.75) / step) * step), Math.min(wMax, Math.ceil((fw * 1.34) / step) * step))
  if (near) return near
  // Nothing legal near the ideal: search every width the bounds allow (or,
  // with no upper bound at all, a wide band above the ideal).
  return scan(wMin, Number.isFinite(wMax) ? wMax : Math.max(wMin, Math.ceil((fw * 64) / step) * step) + 64 * step)
}

/** Last resort for an envelope no pair can satisfy: whole steps, clamped per axis. */
function axisPair(env: Envelope, fw: number, fh: number): Pair {
  const step = env.step
  const axis = (v: number, min: number, max: number) => {
    let x = Math.max(Math.ceil(min / step - 1e-9) * step, Math.round(v / step) * step, step)
    if (Number.isFinite(max)) x = Math.min(Math.max(step, Math.floor(max / step + 1e-9) * step), x)
    return x
  }
  return [axis(fw, env.minWidth, env.maxWidth), axis(fh, env.minHeight, env.maxHeight)]
}

/**
 * The native request and output crop for a job.
 * `allowed` is the tool's size list; `envelope` its envelope (one of the two).
 * `frame` is the edit base's size when the first input image is the frame.
 */
export function planJob(
  target: Pair,
  frame: Pair | null,
  allowed: Pair[] | null,
  envelope: Envelope | null,
): CropPlan | EditPlan | null {
  const [tw, th] = target
  if (allowed && allowed.length) {
    return frame ? planEdit(allowed, frame[0], frame[1], tw * th) : planCrop(allowed, tw, th)
  }
  if (envelope) {
    const fit = fitEnvelope(envelope, tw, th)
    const req: Pair = [fit.width, fit.height]
    if (frame) return fitFrame(req, frame[0], frame[1], true)
    return fit.aspectClamped ? planCrop([req], tw, th) : { request: req, crop: null }
  }
  return null
}

/** One size the picker can offer: the target to send and what comes back. */
export interface SizeLevel {
  /** Size to send as the job's target. */
  target: Pair
  /** Native size the model is asked for. */
  request: Pair
  /** Size of the finished image, after any crop. */
  final: Pair
  /** Historical trim-or-pad dimensions used only to look up saved edit tiers. */
  tierSize?: Pair
}

function distinctAreas(list: Pair[]): number[] {
  return [...new Set(list.map(p => p[0] * p[1]))].sort((a, b) => a - b)
}

/**
 * Sizes an edit of a sw×sh frame can come back at: one per native size tier,
 * smallest first. The target keeps the frame's shape at that tier's area.
 */
export function editLevels(list: Pair[], sw: number, sh: number): SizeLevel[] {
  const out: SizeLevel[] = []
  const seen = new Set<string>()
  for (const area of distinctAreas(list)) {
    const k = Math.sqrt(area / (sw * sh))
    const target: Pair = [Math.max(1, Math.round(sw * k)), Math.max(1, Math.round(sh * k))]
    const plan = planEdit(list, sw, sh, target[0] * target[1])
    const key = plan.request.join('x')
    if (seen.has(key)) continue
    seen.add(key)
    // Padding must not promote a saved choice to a larger native request.
    const tierSize = planFinalSize(fitFrame(plan.request, sw, sh, true))
    out.push({ target, request: plan.request, final: planFinalSize(plan), tierSize })
  }
  return out
}

/** Wasted share of a native pair when its output is cropped to rw:rh. */
export function cropWaste(p: Pair, rw: number, rh: number): number {
  const r = cropTo(p[0], p[1], rw, rh)
  return 1 - (r.width * r.height) / (p[0] * p[1])
}

/**
 * Sizes a rw:rh image can be made at without a frame: per size tier, the
 * native pair that serves the shape exactly or with the least minor crop (at
 * most 10% thrown away), smallest first, deduplicated by the finished size.
 */
export function cropLevels(list: Pair[], rw: number, rh: number): SizeLevel[] {
  const out: SizeLevel[] = []
  const seen = new Set<string>()
  const all = list
    .filter(p => cropWaste(p, rw, rh) <= 0.10 + EPS)
    .map(p => ({ p, r: cropTo(p[0], p[1], rw, rh), waste: cropWaste(p, rw, rh) }))
  // One level per size tier: a pair is dropped when another pair of about the
  // same size (within 1.3×) serves the shape with less thrown away.
  const area = (x: { r: Rect }) => x.r.width * x.r.height
  const cands = all
    .filter(x => !all.some(y => y !== x && y.waste < x.waste - EPS
      && Math.max(area(x), area(y)) <= 1.3 * Math.min(area(x), area(y))))
    .sort((a, b) => area(a) - area(b))
  for (const { r, p } of cands) {
    // A pair already within a hair of the shape (under 0.5%) is used as is,
    // rather than trimmed by a pixel of rounding.
    const target: Pair = cropWaste(p, rw, rh) < 0.005 ? [p[0], p[1]] : [r.width, r.height]
    const plan = planCrop(list, target[0], target[1])
    const final = planFinalSize(plan)
    const key = final.join('x')
    if (seen.has(key)) continue
    seen.add(key)
    out.push({ target: final, request: plan.request, final })
  }
  return out
}

/** The level whose saved short edge is nearest `tier` (ties go to the smaller). */
export function levelByTier(levels: SizeLevel[], tier: number): SizeLevel | null {
  let best: SizeLevel | null = null
  let bestDist = Infinity
  for (const l of levels) {
    const d = Math.abs(Math.min(...(l.tierSize ?? l.final)) - tier)
    if (d < bestDist) { bestDist = d; best = l }
  }
  return best
}
