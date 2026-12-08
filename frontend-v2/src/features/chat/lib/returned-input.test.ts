import { describe, expect, it } from "vitest"
import { combineDrafts, mergeReturnedInputs, type ReturnedInput } from "./returned-input"

const file = (id: string) => ({ id, name: `${id}.png`, mime: "image/png", size: 1, kind: "image",
  sandboxPath: `/workspace/uploads/${id}.png`, url: `https://oss.test/${id}` })

const input = (text: string, selectedSkills: string[] = [], attachments = [] as ReturnType<typeof file>[]): ReturnedInput => ({
  id: text, clientMessageId: text, text, selectedSkills, attachments,
})

describe("mergeReturnedInputs", () => {
  it("returns nothing when Stop canceled no typed message", () => {
    expect(mergeReturnedInputs(undefined)).toBeNull()
    expect(mergeReturnedInputs([])).toBeNull()
  })

  it("joins messages in send order and keeps each skill and file once", () => {
    expect(mergeReturnedInputs([
      input("Make a poster", ["poster-kit"], [file("a")]),
      input("  ", ["poster-kit", "brand"], [file("a"), file("b")]),
      input("Use red"),
    ])).toEqual({
      text: "Make a poster\nUse red",
      selectedSkills: ["poster-kit", "brand"],
      attachments: [file("a"), file("b")],
    })
  })
})

describe("combineDrafts", () => {
  it("puts a later Stop's words after ones not yet taken", () => {
    expect(combineDrafts(
      { text: "Make a poster", selectedSkills: ["poster-kit"], attachments: [file("a")] },
      { text: "Use red", selectedSkills: ["poster-kit", "brand"], attachments: [file("a"), file("b")] },
    )).toEqual({ text: "Make a poster\nUse red", selectedSkills: ["poster-kit", "brand"], attachments: [file("a"), file("b")] })
  })
})
