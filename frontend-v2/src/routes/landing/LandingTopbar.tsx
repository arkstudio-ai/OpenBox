import { useTranslation } from "react-i18next"
import { BrandMark } from "@/features/auth"
import { EnvBadge } from "@/shared/ui/EnvBadge"
import { useStart } from "./useStart"

const SECTIONS = ["video", "poster", "autopilot", "download", "faq"] as const

export function LandingTopbar() {
  const { t } = useTranslation("landing")
  const signIn = useStart("sign_in")
  const start = useStart()

  return (
    <header className="landing-header">
      <div className="landing-wrap landing-header-row">
        <BrandMark dot />
        <EnvBadge />
        <nav className="landing-nav">
          {SECTIONS.map((section) => (
            <a key={section} href={`#${section}`}>
              {t(`nav.${section}`)}
            </a>
          ))}
        </nav>
        <div className="landing-header-actions">
          <button type="button" className="landing-sign-in" onClick={signIn}>
            {t("signIn")}
          </button>
          <button type="button" className="landing-button landing-primary" onClick={start}>
            {t("start")}
          </button>
        </div>
      </div>
    </header>
  )
}
