import { describe, expect, it } from "vitest"
import { parseAndroidRelease } from "./androidRelease"

const release = {
  version: "1.2.13",
  build: 140,
  bytes: 142_749_050,
  publishedAt: "2026-12-04",
  sha256: "a".repeat(64),
}

describe("public Android release metadata", () => {
  it("accepts release information without allowing a manifest to supply an arbitrary download URL", () => {
    expect(parseAndroidRelease({ ...release, url: "https://example.com/other.apk" })).toEqual(release)
  })

  it.each([
    { version: "../download" },
    { build: 0 },
    { bytes: -10 },
    { publishedAt: "unknown" },
    { sha256: "missing" },
  ])("rejects invalid metadata %o", (invalid) => {
    expect(() => parseAndroidRelease({ ...release, ...invalid })).toThrow("Invalid Android release metadata")
  })
})
