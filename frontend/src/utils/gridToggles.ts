// What a grid's labels mean: which toggles it gets, and what is left of the
// grid once some values are off. See docs/STIMMA_FORMATS.md, "Labels".

export type Labels = Record<string, string>[]
/** Values switched off, by group key: { 'col:Steps': ['500', '1000'] } */
export type OffValues = Record<string, string[]>

export interface ToggleGroup {
  key: string
  name: string
  values: string[]
}

/** Labels as the viewer needs them, or null when a side has none. */
export function readLabels(raw: unknown, count: number): Labels | null {
  if (!Array.isArray(raw) || raw.length !== count) return null
  if (!raw.every(entry => entry && typeof entry === 'object' && !Array.isArray(entry))) return null
  return raw.map(entry => Object.fromEntries(Object.entries(entry).map(([name, value]) => [name, String(value ?? '')])))
}

/** Changes when a grid's rows or columns do, and not when only its cells do. */
export function gridLayout(content: Record<string, unknown>): string {
  return JSON.stringify(['rows', 'cols', 'row_headers', 'col_headers', 'row_labels', 'col_labels'].map(key => content[key] ?? null))
}

/** One group for every name with more than one value. */
export function toggleGroups(colLabels: Labels | null, rowLabels: Labels | null): ToggleGroup[] {
  const groups: ToggleGroup[] = []
  for (const [axis, labels] of [['col', colLabels], ['row', rowLabels]] as const) {
    const values = new Map<string, Set<string>>()
    for (const entry of labels || []) {
      for (const [name, value] of Object.entries(entry)) {
        if (!values.has(name)) values.set(name, new Set())
        values.get(name)!.add(value)
      }
    }
    for (const [name, set] of values) {
      if (set.size > 1) groups.push({ key: `${axis}:${name}`, name, values: [...set] })
    }
  }
  return groups
}

/** Indices still showing on one side. */
export function visibleIndices(count: number, axis: 'row' | 'col', labels: Labels | null, off: OffValues): number[] {
  return Array.from({ length: count }, (_, i) => i).filter(i =>
    !labels || Object.entries(labels[i] || {}).every(([name, value]) => !off[`${axis}:${name}`]?.includes(value)))
}

/** The names that still differ among what's showing; the rest say nothing. */
export function varyingNames(labels: Labels | null, visible: number[]): string[] {
  if (!labels || !visible.length) return []
  return Object.keys(labels[visible[0]] || {}).filter(name => new Set(visible.map(i => labels[i]?.[name])).size > 1)
}

/** One line for some of a row's labels. A bare number keeps its name. */
export function labelText(entry: Record<string, string>, names: string[]): string {
  return names.map(name => {
    const value = entry[name] ?? ''
    return value.trim() && Number.isFinite(Number(value)) ? `${name} ${value}` : value
  }).filter(Boolean).join(' · ')
}

export interface HeadingLevel {
  name: string
  runs: { value: string; start: number; span: number }[]
}

/** Nested headings: a level per name that differs, equal neighbours as one run. */
export function headingLevels(labels: Labels | null, visible: number[]): HeadingLevel[] {
  if (!labels) return []
  const names = varyingNames(labels, visible)
  return names.map((name, depth) => {
    const runs: (HeadingLevel['runs'][number] & { path: string })[] = []
    visible.forEach((index, at) => {
      const path = JSON.stringify(names.slice(0, depth + 1).map(n => labels[index][n]))
      const last = runs[runs.length - 1]
      if (last && depth < names.length - 1 && last.path === path) last.span++
      else runs.push({ path, value: labels[index][name] ?? '', start: at, span: 1 })
    })
    return { name, runs: runs.map(({ value, start, span }) => ({ value, start, span })) }
  })
}
