import { paths } from "@/shared/router/paths"

/** The sections of the admin console, in nav order. */
export const ADMIN_SECTIONS = [
  "fleet",
  "skills",
  "billing",
  "resellers",
  "pricing",
  "trajectories",
  "examples",
  "notifications",
  "messages",
  "accounts",
] as const

export type AdminSection = (typeof ADMIN_SECTIONS)[number]

/**
 * Landing link per column. Skills and billing point at the tab-less path so the
 * URL stays short; their routes fall back to the first tab on their own.
 */
export const ADMIN_SECTION_PATHS: Record<AdminSection, string> = {
  fleet: paths.adminFleet,
  accounts: paths.adminAccounts,
  notifications: paths.adminNotifications,
  messages: paths.adminMessages(),
  skills: paths.adminSkills(),
  billing: paths.adminBilling(),
  resellers: paths.adminResellers(),
  pricing: paths.adminPricing,
  trajectories: paths.adminTrajectories(),
  examples: paths.adminExamples(),
}

/**
 * Which column owns a pathname. Matching on the first segment under
 * `/app/admin` keeps deep links (`billing/workspaces/:id`) highlighted on their
 * own column, and the `fleet` fallback agrees with the index redirect.
 */
export function activeAdminSection(pathname: string): AdminSection {
  const rest = pathname.startsWith(paths.admin) ? pathname.slice(paths.admin.length) : ""
  const segment = rest.split("/").filter(Boolean)[0]
  return ADMIN_SECTIONS.find((section) => section === segment) ?? "fleet"
}

export interface AdminLayout {
  /** Show the column heading. A session detail has its own identity header instead. */
  heading: boolean
}

export function adminLayout(pathname: string): AdminLayout {
  if (activeAdminSection(pathname) !== "trajectories") return { heading: true }
  // Every column shares one panel width, the trajectory viewer included: a
  // column that ran to both edges of the window read as a different page. The
  // viewer already knows how to work in a narrower pane — its workspace is a
  // container query that folds the agent tree away below 80rem and hands that
  // filtering to the toolbar's agent menu, which is always present.
  // The session detail and the lite turn detail carry their own identity header.
  const root = paths.adminTrajectories()
  return {
    heading:
      !pathname.startsWith(`${root}/sessions/`) &&
      !/\/users\/[^/]+\/turns\//.test(pathname.slice(root.length)),
  }
}
