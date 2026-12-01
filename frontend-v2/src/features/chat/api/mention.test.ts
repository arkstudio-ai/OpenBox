import { describe, expect, it } from "vitest"
import { mentionableSkills } from "./mention"

describe("mentionableSkills", () => {
  // unified_skill_registry lists a replaced package beside the built-in of the
  // same name (shadowed_by); the mention menu named both.
  it("drops a package a built-in of the same name replaces", () => {
    const skills = mentionableSkills([
      { name: "docx", description: "built-in" },
      { name: "docx", description: "installed copy", shadowed_by: "builtin" },
      { name: "pdf", model_invocable: false },
      { name: "background", user_invocable: false },
    ])
    expect(skills.map((s) => s.description ?? s.name)).toEqual(["built-in", "pdf"])
  })
})
