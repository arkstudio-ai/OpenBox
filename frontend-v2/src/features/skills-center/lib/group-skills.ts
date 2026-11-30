// Grouping installed skills back into the things that were actually installed.
//
// A skill pack is one install that unpacks into many skills: cloning
// anthropic/skills lands 19 SKILL.md files under one directory, and the scan
// reports 19 entries that all carry the same install_dir. Listing them flat
// makes "我的" read as 23 installs when the person performed four, and — worse
// — the uninstall on any one row is addressed by install_dir, so removing
// "docx" would take the other 18 with it without saying so.
//
// A built-in Skill can also keep a name an installed package uses
// (`shadowed_by`, backend switch `unified_skill_registry`): the listing then
// carries the built-in and, on a row of its own, the replaced package. The two
// never share a group, and the package says that it is the inactive one.
import type { InstalledSkill, ListingState } from "@/features/skills-center/types"

export interface SkillGroup {
  /** The directory the install produced — what uninstall actually removes. */
  id: string
  /** Unique among the groups, for list keys: `id` repeats when a built-in
   *  keeps the name of an installed package. Absent: use `id`. */
  key?: string
  /** Shown as the row title. */
  name: string
  members: InstalledSkill[]
  /** A pack is anything one install left behind as more than one skill. */
  isPack: boolean
  /** Only container installs can be removed from here. */
  removable: boolean
  /** Where it came from — decides which badge the row wears. */
  origin: "container" | "builtin" | "host"
  /** Product grouping supplied by the backend's durable install registry. */
  category: "personal" | "store" | "installed" | "builtin" | "host"
  publicationStatus: "unpublished" | "published" | "withdrawn" | null
  /** The operator's shelf decision about this group's public release. */
  listing: ListingState | null
  /** Why it was rejected or delisted, when the operator gave a reason. */
  listingNote?: string
  /** Published by an admin, so the store shelves it as ours. */
  isOfficial: boolean
  /** What replaces this whole install (every member is shadowed): it is inactive. */
  shadowedBy?: string
  /** Members of a pack that a built-in of the same name replaces. */
  shadowedMembers?: string[]
  libraryId?: string
  catalogId?: string
  publishedAt?: string
  icon?: string
  description?: string
}

function legacyCategory(skill: InstalledSkill): SkillGroup["category"] {
  if (skill.source === "builtin") return "builtin"
  if (skill.source === "container") return "installed"
  return "host"
}

export function groupSkills(skills: InstalledSkill[]): SkillGroup[] {
  const byKey = new Map<string, InstalledSkill[]>()
  for (const skill of skills) {
    // Host skills have no install_dir; they are their own group and are not
    // removable anyway. Directories and host names are separate key spaces, so
    // a built-in never joins an installed package that shares its name.
    const key = skill.install_dir ? `dir:${skill.install_dir}` : `name:${skill.name}`
    const bucket = byKey.get(key)
    if (bucket) bucket.push(skill)
    else byKey.set(key, [skill])
  }

  const groups: SkillGroup[] = []
  for (const [key, members] of byKey) {
    const id = members[0].install_dir || members[0].name
    const isPack = members.length > 1
    const first = members[0]
    const category = first.category ?? legacyCategory(first)
    const shadowed = members.filter((m) => m.shadowed_by).map((m) => m.name)
    const allShadowed = shadowed.length === members.length
    groups.push({
      id,
      key,
      // A pack is named by its directory, since no single member's name
      // describes the whole thing.
      name: isPack ? id : first.name,
      members,
      isPack,
      removable: members.some((m) => m.source === "container"),
      origin: members.some((m) => m.source === "container")
        ? "container"
        : members.some((m) => m.source === "builtin")
          ? "builtin"
          : "host",
      category,
      // `publication_status` is what the sandbox listing carries; `status` is
      // the same value on a library-only row, which never reached a sandbox.
      publicationStatus:
        category === "personal"
          ? (first.publication_status ?? first.status ?? "unpublished")
          : null,
      listing: category === "personal" ? (first.listing ?? null) : null,
      listingNote: category === "personal" ? (first.listing_note ?? undefined) : undefined,
      isOfficial: category === "personal" && Boolean(first.is_official),
      shadowedBy: allShadowed ? (first.shadowed_by ?? undefined) : undefined,
      shadowedMembers: !allShadowed && shadowed.length ? shadowed : undefined,
      libraryId: first.library_id ?? undefined,
      catalogId: first.catalog_id ?? undefined,
      publishedAt: first.published_at ?? undefined,
      icon: isPack ? undefined : first.icon,
      description: isPack ? undefined : first.description,
    })
  }

  // Packs first, then alphabetical: the biggest thing installed is the one
  // someone is most likely looking for. Of two rows with one name, the active
  // one comes first.
  return groups.sort((a, b) => {
    if (a.isPack !== b.isPack) return a.isPack ? -1 : 1
    return a.name.localeCompare(b.name) || Number(Boolean(a.shadowedBy)) - Number(Boolean(b.shadowedBy))
  })
}
