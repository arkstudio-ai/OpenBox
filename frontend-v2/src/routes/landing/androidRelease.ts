export const androidDistribution = "/api/downloads/android"

export type AndroidRelease = {
  version: string
  build: number
  bytes: number
  publishedAt: string
  sha256: string
  format: "apk" | "zip"
}

export function parseAndroidRelease(value: unknown): AndroidRelease {
  if (!value || typeof value !== "object") throw new Error("Invalid Android release metadata")
  const { version, build, bytes, publishedAt, sha256, format = "zip" } = value as Partial<AndroidRelease>
  if (
    typeof version !== "string" ||
    !/^\d+\.\d+\.\d+$/.test(version) ||
    typeof build !== "number" ||
    !Number.isSafeInteger(build) ||
    build < 1 ||
    typeof bytes !== "number" ||
    !Number.isSafeInteger(bytes) ||
    bytes < 1 ||
    typeof publishedAt !== "string" ||
    !/^\d{4}-\d{2}-\d{2}$/.test(publishedAt) ||
    !Number.isFinite(Date.parse(publishedAt)) ||
    typeof sha256 !== "string" ||
    !/^[0-9a-f]{64}$/.test(sha256) ||
    (format !== "apk" && format !== "zip")
  ) {
    throw new Error("Invalid Android release metadata")
  }
  return { version, build, bytes, publishedAt, sha256, format }
}
