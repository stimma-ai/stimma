/**
 * Photo uploads from every composer share one limit: a phone picking dozens
 * of photos, picking again mid-batch, or two composers on one chat never
 * open more than a few uploads at once.
 */
const CONCURRENCY = 3
const waiting: Array<() => void> = []
let active = 0

export async function limitUpload<T>(work: () => Promise<T>): Promise<T> {
  // A finishing upload hands its slot straight to the next one waiting.
  if (active >= CONCURRENCY) await new Promise<void>(resolve => waiting.push(resolve))
  else active++
  try {
    return await work()
  } finally {
    const next = waiting.shift()
    if (next) next()
    else active--
  }
}
