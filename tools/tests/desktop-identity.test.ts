import { channelAppIdentity, updaterCacheDirName } from "../desktop-identity.ts";

function eq(actual: unknown, expected: unknown): void {
  if (actual !== expected) throw new Error(`expected ${expected}, got ${actual}`);
}

Deno.test("each desktop channel stages updates in its own cache directory", () => {
  const channels = ["production", "beta", "canary", "sandbox"];
  const dirs = channels.map((channel) => updaterCacheDirName(channelAppIdentity(channel).packageName));
  eq(new Set(dirs).size, channels.length);
});

Deno.test("production keeps the original updater cache directory", () => {
  eq(updaterCacheDirName(channelAppIdentity("production").packageName), "stimma-shell-updater");
  eq(updaterCacheDirName(channelAppIdentity("beta").packageName), "stimma-beta-shell-updater");
  eq(updaterCacheDirName(channelAppIdentity("canary").packageName), "stimma-canary-shell-updater");
});

Deno.test("sandbox and debug share the debug install and its cache", () => {
  eq(channelAppIdentity("sandbox").packageName, channelAppIdentity("debug").packageName);
  eq(channelAppIdentity("sandbox").bundleId, channelAppIdentity("debug").bundleId);
});
