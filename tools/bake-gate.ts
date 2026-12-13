/**
 * Production promotion bake-gate evaluator.
 *
 * Checks the `stimma/bake` commit status posted by `.github/workflows/bake.yml`
 * on the exact commit and beta version being promoted to production.
 */

export const BAKE_STATUS_CONTEXT = "stimma/bake";

export interface CommitStatusEntry {
  context?: string;
  state?: string;
  description?: string;
  target_url?: string;
}

export interface BakeGateDecision {
  ok: boolean;
  state: string;
  description: string;
  targetUrl: string | null;
}

export function evaluateBakeGate(
  statuses: CommitStatusEntry[],
  expectedBetaTag?: string | null,
): BakeGateDecision {
  // GitHub returns statuses newest-first. When promoting a specific beta tag,
  // only accept a status whose description is bound to that exact beta tag
  // (`vX.Y.Z-beta.N: ...`), so a bake of another channel/version cannot pass it.
  const prefix = expectedBetaTag ? `${expectedBetaTag}: ` : null;
  const match = statuses.find((entry) => {
    if (entry.context !== BAKE_STATUS_CONTEXT) return false;
    if (!prefix) return true;
    return (entry.description || "").startsWith(prefix);
  });
  if (!match) {
    return {
      ok: false,
      state: "missing",
      description: expectedBetaTag
        ? `No '${BAKE_STATUS_CONTEXT}' status found for ${expectedBetaTag}.`
        : `No '${BAKE_STATUS_CONTEXT}' status found for this commit.`,
      targetUrl: null,
    };
  }
  const state = (match.state || "unknown").toLowerCase();
  return {
    ok: state === "success",
    state,
    description: match.description || `Bake status is ${state}.`,
    targetUrl: match.target_url || null,
  };
}
