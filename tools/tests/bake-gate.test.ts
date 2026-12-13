import { assertEquals } from "https://deno.land/std@0.220.0/assert/mod.ts";
import { BAKE_STATUS_CONTEXT, evaluateBakeGate } from "../bake-gate.ts";

Deno.test("bake gate blocks when no stimma/bake status exists", () => {
  const result = evaluateBakeGate([
    { context: "other/check", state: "success", description: "unrelated" },
  ], "v1.0.19-beta.4");
  assertEquals(result.ok, false);
  assertEquals(result.state, "missing");
});

Deno.test("bake gate requires matching beta tag when promoting a beta", () => {
  const wrongVersion = evaluateBakeGate([
    {
      context: BAKE_STATUS_CONTEXT,
      state: "success",
      description: "v1.0.19-beta.3: safe (beta 1.0.19-beta.3)",
    },
  ], "v1.0.19-beta.4");
  assertEquals(wrongVersion.ok, false);
  assertEquals(wrongVersion.state, "missing");

  const exact = evaluateBakeGate([
    {
      context: BAKE_STATUS_CONTEXT,
      state: "success",
      description: "v1.0.19-beta.4: safe (6/6 platforms)",
      target_url: "https://github.com/stimma-ai/stimma/actions/runs/123",
    },
    {
      context: BAKE_STATUS_CONTEXT,
      state: "failure",
      description: "v1.0.19-beta.4: blocked",
    },
  ], "v1.0.19-beta.4");
  assertEquals(exact.ok, true);
  assertEquals(exact.state, "success");
  assertEquals(exact.targetUrl, "https://github.com/stimma-ai/stimma/actions/runs/123");
});

Deno.test("bake gate blocks on failure or pending status", () => {
  for (const state of ["failure", "pending", "error"]) {
    const result = evaluateBakeGate([
      { context: BAKE_STATUS_CONTEXT, state, description: "v1.0.19-beta.4: blocked" },
    ], "v1.0.19-beta.4");
    assertEquals(result.ok, false);
    assertEquals(result.state, state);
  }
});
