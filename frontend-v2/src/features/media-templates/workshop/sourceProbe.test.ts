import { describe, expect, it } from "vitest"
import { clipDuration, nearestRatio } from "./sourceProbe"

describe("source probe", () => {
  it("picks the closest supported ratio for landscape, portrait and square", () => {
    expect(nearestRatio(1920, 1080)).toBe("16:9")
    expect(nearestRatio(1080, 1920)).toBe("9:16")
    expect(nearestRatio(720, 1280)).toBe("9:16")
    expect(nearestRatio(1080, 1080)).toBe("1:1")
    expect(nearestRatio(1440, 1080)).toBe("4:3")
    expect(nearestRatio(1080, 1350)).toBe("3:4")
    expect(nearestRatio(2560, 1080)).toBe("21:9")
  })

  it("keeps the segment between 5 and 15 whole seconds", () => {
    expect(clipDuration(62.4)).toBe(15)
    expect(clipDuration(9.9)).toBe(9)
    expect(clipDuration(2)).toBe(5)
  })
})
