import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router"

import { AuthShell } from "@/features/auth"
import { useAuthStore } from "@/shared/api/auth-store"
import { useAndroidRelease } from "@/routes/landing/useAndroidRelease"
import { inWeChat, onApplePhone } from "@/shared/lib/device"
import { paths } from "@/shared/router/paths"

const primary = "bg-ink text-bg flex h-11 items-center justify-center gap-2 rounded-lg text-sm"
const secondary = "border-hair text-ink flex h-11 items-center justify-center rounded-lg border text-sm"

/** Where a referred customer lands after signing up: install the App, then sign in with the same account. */
export default function GetAppRoute() {
  const { t } = useTranslation("landing")
  const account = useAuthStore((s) => s.user?.username)
  const signedIn = useAuthStore((s) => s.isAuthenticated)
  const { release, href, metadata } = useAndroidRelease()
  const apple = onApplePhone()

  return (
    <AuthShell>
      <div className="flex flex-col gap-3">
        <h1 className="text-3xl">{t(signedIn ? "getApp.titleSignedIn" : "getApp.title")}</h1>
        <p className="text-n700 text-sm">
          {signedIn && account ? t("getApp.bodySignedIn", { account }) : t("getApp.body")}
        </p>
        {inWeChat() && (
          <p role="note" className="bg-n100 text-ink rounded-lg px-3 py-2 text-sm">
            {t("download.wechat")}
          </p>
        )}
        {apple ? (
          <p className="text-n700 text-sm">{t("getApp.apple")}</p>
        ) : href ? (
          <>
            <a href={href} className={primary}>
              <Download size={18} aria-hidden />
              {t("download.button")}
            </a>
            <p className="text-n600 text-xs">
              {t(metadata?.format === "apk" ? "download.install" : "download.installArchive")}
            </p>
          </>
        ) : release.isError ? (
          <div role="status" className="flex flex-col gap-2 text-sm">
            <p>{t("download.unavailable")}</p>
            <button type="button" className={secondary} onClick={() => void release.refetch()}>
              {t("download.retry")}
            </button>
          </div>
        ) : (
          <p role="status" className="text-n700 text-sm">
            {t("download.loading")}
          </p>
        )}
        <Link to={paths.billing("purchase")} className={apple ? primary : secondary}>
          {t("getApp.plans")}
        </Link>
        <Link to={paths.app} className={secondary}>
          {t("getApp.web")}
        </Link>
      </div>
    </AuthShell>
  )
}
