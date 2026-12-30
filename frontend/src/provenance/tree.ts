/**
 * The flat, newest-first step list as a tree. A run is a line of steps, each
 * made from the next; it ends where history does, or forks where a step took
 * several things in. Each branch of a fork is read only when it is drawn, so a
 * history that keeps reusing the same pictures stays cheap.
 */
import type { ViewInput, ViewStep } from './types.ts'

export interface RunNode {
  step: ViewStep
  /** Inputs to show as tiles: those the next step in the run doesn't already show. */
  inputs: ViewInput[]
}

export interface Branch {
  key: string
  input: ViewInput
  /** What the step used it as: "Start frame", "Image 2", "Clip 3 · Cropped". */
  label: string
  /** The step that made it, or null when the history doesn't reach it. */
  step: ViewStep | null
}

export interface Run {
  nodes: RunNode[]
  fork: Branch[]
}

export type StepIndex = Map<string, ViewStep>

export function indexSteps(steps: ViewStep[]): StepIndex {
  const index: StepIndex = new Map()
  for (const step of steps) if (step.id && !index.has(step.id)) index.set(step.id, step)
  return index
}

const stepOf = (input: ViewInput, index: StepIndex) => (input.stepId && index.get(input.stepId)) || null

const COUNTED: Record<string, string> = { 'Input image': 'Image', 'Input video': 'Clip', 'Input audio': 'Audio' }

function branchLabel(step: ViewStep, input: ViewInput): string {
  const same = step.inputs.filter(other => other.role === input.role)
  const name = same.length > 1 ? `${COUNTED[input.role] || input.role} ${same.indexOf(input) + 1}` : input.role
  return [name, input.preprocessor, ...input.badges].filter(Boolean).join(' · ')
}

export function runFrom(start: ViewStep, index: StepIndex): Run {
  const nodes: RunNode[] = []
  const seen = new Set<ViewStep>()
  for (let step: ViewStep | null = start; step;) {
    seen.add(step)
    const { inputs } = step
    if (inputs.length > 1 && inputs.some(input => stepOf(input, index))) {
      nodes.push({ step, inputs: [] })
      const from = step
      return { nodes, fork: inputs.map(input => ({ key: input.key, input, label: branchLabel(from, input), step: stepOf(input, index) })) }
    }
    let next: ViewStep | null = inputs.length === 1 ? stepOf(inputs[0], index) : null
    if (next && seen.has(next)) next = null
    // The next step shows this picture, unless the tool saw a changed one.
    const shown = next && !inputs[0].preprocessor && !inputs[0].badges.length
    nodes.push({ step, inputs: shown ? [] : inputs })
    step = next
  }
  return { nodes, fork: [] }
}

/** Every step reachable from `start`, itself included. */
function reach(start: ViewStep, index: StepIndex, seen = new Set<ViewStep>()): Set<ViewStep> {
  const pending = [start]
  while (pending.length) {
    const step = pending.pop()!
    if (seen.has(step)) continue
    seen.add(step)
    for (const input of step.inputs) {
      const from = stepOf(input, index)
      if (from) pending.push(from)
    }
  }
  return seen
}

/**
 * The whole history. Steps nothing points at (past a deleted step, or on the
 * share page, whose steps carry no ids) follow on in the order they came.
 */
export function buildRuns(steps: ViewStep[], index: StepIndex): Run[] {
  const runs: Run[] = []
  const seen = new Set<ViewStep>()
  for (const step of steps) {
    if (seen.has(step)) continue
    reach(step, index, seen)
    const run = runFrom(step, index)
    const last = runs[runs.length - 1]
    if (last && !last.fork.length) {
      last.nodes.push(...run.nodes)
      last.fork = run.fork
    } else {
      runs.push(run)
    }
  }
  return runs
}

export type StripItem = { picture: ViewInput } | { more: number }

/**
 * A closed branch as pictures, newest first: all of them up to three. A longer
 * line keeps its two ends, the second being where it started. A longer fork has
 * no single start, so it keeps its first and a count.
 */
export function branchStrip(branch: Branch, index: StepIndex): StripItem[] {
  if (!branch.step?.made) return [{ picture: branch.input }]
  const { fork } = runFrom(branch.step, index)
  const pictures: ViewInput[] = []
  const drawn = new Set<string>()
  const add = (picture: ViewInput) => {
    if (picture.stepId && drawn.has(picture.stepId)) return
    if (picture.stepId) drawn.add(picture.stepId)
    pictures.push(picture)
  }
  // Breadth first, so a fork reads as the clip, then its start and end frame.
  const pending = [branch.step]
  const seen = new Set(pending)
  for (const step of pending) {
    if (step.made) add(step.made)
    for (const input of step.inputs) {
      const from = stepOf(input, index)
      if (!from) add(input)
      else if (!seen.has(from)) {
        seen.add(from)
        pending.push(from)
      }
    }
  }
  if (pictures.length <= 3) return pictures.map(picture => ({ picture }))
  const first = { picture: pictures[0] }
  return fork.length
    ? [first, { more: pictures.length - 1 }]
    : [first, { more: pictures.length - 2 }, { picture: pictures[pictures.length - 1] }]
}
