import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LangPill } from "@/features/auth"
import { LegalFooter } from "@/shared/legal/LegalLinks"
import { useStart } from "./useStart"

export function LandingOutro() {
  const { t } = useTranslation("landing")
  const start = useStart()
  return (
    <div className="landing-wrap landing-outro">
      <section className="landing-outro-cta">
        <h2>{t("final.title")}</h2>
        <div className="landing-actions">
          <button type="button" className="landing-button landing-primary" onClick={start}>
            {t("start")}
          </button>
          <a className="landing-button" href="#download">
            <Download size={17} aria-hidden />
            {t("download.heroButton")}
          </a>
        </div>
      </section>
      <footer className="landing-footer">
        <LegalFooter />
        <LangPill />
      </footer>
    </div>
  )
}
