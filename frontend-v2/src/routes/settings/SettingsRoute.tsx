import { SeatsPage } from "@/shared/demo/SeatsPage"
import { LoginLogPage } from "@/shared/demo/LoginLogPage"
import { OperationLogPage } from "@/shared/demo/OperationLogPage"
import { Link } from "react-router"
import { cn } from "@/shared/lib/cn"
import { useAuthStore } from "@/shared/api/auth-store"
import { useTranslation } from "react-i18next"
import { Navigate, useParams } from "react-router"
import { paths } from "@/shared/router/paths"
import {
  SettingsNav,
  SETTINGS_TABS,
  type SettingsTab,
  AccountPage,
  ModelsPage,
  BrowserPage,
  PublishPage,
  AppearancePage,
  VoicePage,
  AssistantPage,
} from "@/features/settings"
import { useVoiceEnabled } from "@/features/voice"

// Demo build: an enterprise's settings are these two logs.
// eslint-disable-next-line i18next/no-literal-string -- route segments, not copy
const ENTERPRISE_LOGS = ["loginlog", "oplog"] as const

function ActivePage({ tab }: { tab: SettingsTab }) {
  switch (tab) {
    case "team":
      // Demo build: the team is the enterprise's seats.
      return <SeatsPage />
    case "loginlog":
      return <LoginLogPage />
    case "models":
      return <ModelsPage />
    case "assistant":
      return <AssistantPage />
    case "voice":
      return <VoicePage />
    case "browser":
      return <BrowserPage />
    case "publish":
      return <PublishPage />
    case "appearance":
      return <AppearancePage />
    default:
      return <AccountPage />
  }
}

/**
 * Panel geometry from DEEIX-Chat's `app-settings-panel`: the rail and the
 * content ride together in one centred 1230px column, the rail capped at 16rem
 * and the content at 1080px, and the pair stacks below `xl`. The content is
 * dropped well down the page on a wide window so the section heading clears
 * the rail's title rather than racing it.
 */
export default function SettingsRoute() {
  const { t } = useTranslation("settings")
  const { tab } = useParams()
  const voiceEnabled = useVoiceEnabled()
  // Demo build: 登录日志 belongs to the enterprise's main account only.
  const mainAccount = useAuthStore((s) => !!s.user?.demo && (s.user.demo.seat ?? 1) === 1)
  const enterprise = useAuthStore((s) => !!s.user?.demo)
  if (tab === "usage") return <Navigate to={paths.billing("usage")} replace />
  // Demo build: for an enterprise the whole of 设置 is its two logs — sign-ins
  // and business operations — and only its main account has them.
  if (enterprise) {
    if (!mainAccount) return <Navigate to={paths.newChat()} replace />
    const log = tab === "oplog" ? "oplog" : "loginlog"
    return (
      <div className="flex min-h-0 w-full flex-1 overflow-hidden">
        <main className="scr min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-x-none">
          <div className="mx-auto w-full max-w-[1080px] min-w-0 space-y-5 px-3 py-6 md:px-6 xl:py-10">
            <div className="flex gap-1.5">
              {ENTERPRISE_LOGS.map((item) => (
                <Link
                  key={item}
                  to={paths.settings(item)}
                  replace
                  aria-current={log === item ? "page" : undefined}
                  className={cn(
                    "flex h-9 items-center rounded-md px-3.5 text-sm font-medium",
                    log === item ? "bg-n200 text-ink" : "text-n800 hover:bg-hairsoft",
                  )}
                >
                  {t(`nav.${item}`)}
                </Link>
              ))}
            </div>
            <div>
              <h1 className="text-xl font-semibold xl:text-2xl">{t(`nav.${log}`)}</h1>
              <p className="text-n600 mt-1 text-sm">{t(`hint.${log}`)}</p>
            </div>
            {log === "oplog" ? <OperationLogPage /> : <LoginLogPage />}
          </div>
        </main>
      </div>
    )
  }
  // 语音通话 only where this deployment takes calls.
  const tabs = SETTINGS_TABS.filter(
    (item) => (item !== "voice" || voiceEnabled) && (item !== "loginlog" || mainAccount),
  )
  const active: SettingsTab = tabs.includes(tab as SettingsTab) ? (tab as SettingsTab) : "account"

  return (
    <div className="flex min-h-0 w-full flex-1 overflow-hidden">
      <div className="mx-auto flex min-h-0 w-full max-w-[1230px] flex-col gap-4 overflow-hidden px-3 py-4 md:px-6 xl:flex-row xl:gap-8 xl:px-0 xl:py-6">
        <SettingsNav active={active} tabs={tabs} />
        <main className="scr min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-x-none">
          <div className="mx-auto w-full max-w-[1080px] min-w-0 xl:pt-20">
            <div className="space-y-6 pb-8 md:space-y-7 xl:space-y-8 xl:pb-10">
              <section className="space-y-4 px-0.5 md:space-y-5 xl:space-y-6">
                <div className="flex min-h-9 flex-col justify-center md:min-h-10">
                  <h2 className="text-md font-semibold">{t(`nav.${active}`)}</h2>
                  <p className="text-n600 text-sm">{t(`hint.${active}`)}</p>
                </div>
                <ActivePage tab={active} />
              </section>
            </div>
          </div>
        </main>
      </div>
    </div>
  )
}
