import { useMemo } from "react"
import { useTranslation } from "react-i18next"
import { useLocation, useMatch, useSearchParams } from "react-router"
import { useAssistantNames } from "@/shared/appearance/useAssistantNames"
import { paths, routePatterns } from "@/shared/router/paths"
import type { Session } from "@/shared/types/api"
import { useProjectsQuery } from "../api/projects"
import { useSessionsQuery } from "../api/sessions"
import { useWorkspaceUi } from "../stores/ui"
import { resolveNewChatProject } from "../lib/newChatProject"
import { standalonePage, type StandalonePage } from "../lib/standalonePage"

type Translate = (key: string, options?: Record<string, unknown>) => string

function pageHeading(
  page: StandalonePage,
  t: Translate,
  assistantName: string,
): { title: string; subtitle: string } {
  switch (page) {
    case "assistant":
      return { title: assistantName, subtitle: t("assistantHint") }
    case "billing":
      return { title: t("billing"), subtitle: "" }
    case "settings":
      return { title: t("settings"), subtitle: t("settings:subtitle", { ns: "settings" }) }
    case "desktop":
      return { title: t("desktop"), subtitle: t("desktopHint") }
    case "cron":
      return { title: t("scheduledTasks"), subtitle: t("scheduledTasksHint") }
    case "resources":
      return { title: t("resourceCenter"), subtitle: t("resourceCenterHint") }
    case "authCenter":
      return { title: t("authCenter"), subtitle: t("authCenterHint") }
    case "skills":
      return { title: t("skillCenter"), subtitle: t("skillCenterHint") }
    case "mediaWorkshop":
      return { title: t("mediaTemplates.workshop.title", { ns: "skills" }), subtitle: "" }
    case "wiki":
      return { title: t("wiki"), subtitle: t("wikiHint") }
    case "memory":
      return { title: t("memory"), subtitle: t("memoryHint") }
    case "memoryDebug":
      return { title: t("memoryDebug"), subtitle: t("memoryDebugHint") }
    case "admin":
      return { title: t("adminConsole"), subtitle: t("adminConsoleHint") }
  }
}

interface Heading {
  /** The standalone page in view, or null on the chat surface. */
  page: StandalonePage | null
  /** The open conversation, when the URL names one that exists. */
  session: Session | null
  title: string
  subtitle: string
}

/** What the topbar calls the current page. Centres name themselves; the
 *  greeting page is "new chat" plus the project the first message will be
 *  filed under; a session shows its own title and project. */
export function useTopbarHeading(): Heading {
  const location = useLocation()
  const page = standalonePage(location.pathname)
  const { t } = useTranslation(page === "mediaWorkshop" ? ["workspace", "skills"] : "workspace")
  // Only a chat URL names the viewer's conversation; admin pages reuse the
  // `:sessionId` segment for sessions that belong to other people.
  const sessionId = useMatch(`${paths.app}/${routePatterns.chat}`)?.params.sessionId
  const [params] = useSearchParams()
  const sessions = useSessionsQuery()
  const projects = useProjectsQuery()
  const selectedProject = useWorkspaceUi((s) => s.selectedProject)
  const assistantName = useAssistantNames().title

  const session = useMemo(
    () => (sessions.data ?? []).find((s) => s.id === sessionId) ?? null,
    [sessions.data, sessionId],
  )
  const project = useMemo(
    () => (projects.data ?? []).find((p) => p.id === session?.project_id) ?? null,
    [projects.data, session],
  )

  if (page) return { page, session, ...pageHeading(page, t, assistantName) }
  if (!sessionId) {
    const { projectName } = resolveNewChatProject({
      requested: params.get("project"),
      selected: selectedProject,
      projects: projects.data ?? [],
    })
    return { page, session, title: t("newChat"), subtitle: projectName ?? t("unsorted") }
  }
  return {
    page,
    session,
    title: session?.title ?? t("untitledChat"),
    subtitle: project?.name ?? t("unsorted"),
  }
}
