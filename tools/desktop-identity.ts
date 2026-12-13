/**
 * Per-channel identity for packaged desktop builds. Mirrors the release
 * workflow mapping; update continuity depends on identical values across
 * versions of a channel.
 */
export interface DesktopIdentity {
  bundleId: string;
  productName: string;
  /**
   * package.json `name` baked into the build. electron-builder derives
   * `updaterCacheDirName` (`<name>-updater`) from it, which is where
   * electron-updater stages downloads and where the Windows installer keeps
   * its copy for differential updates. Each channel needs its own, or channels
   * installed side by side delete and diff against each other's downloads.
   * Production keeps the original name so its cache directory never moves.
   */
  packageName: string;
}

export function channelAppIdentity(channel: string): DesktopIdentity {
  switch (channel) {
    case "production":
      return { bundleId: "ai.stimma.stimma", productName: "Stimma", packageName: "stimma-shell" };
    case "beta":
      return { bundleId: "ai.stimma.stimma.beta", productName: "Stimma Beta", packageName: "stimma-beta-shell" };
    case "canary":
      return { bundleId: "ai.stimma.stimma.canary", productName: "Stimma Canary", packageName: "stimma-canary-shell" };
    default:
      // Sandbox/debug builds are "Stimma Debug" and share one install, so
      // they share one cache too.
      return { bundleId: "ai.stimma.stimma.debug", productName: "Stimma Debug", packageName: "stimma-debug-shell" };
  }
}

/** The cache directory name electron-builder derives from a package name. */
export function updaterCacheDirName(packageName: string): string {
  return `${packageName.toLowerCase()}-updater`;
}
