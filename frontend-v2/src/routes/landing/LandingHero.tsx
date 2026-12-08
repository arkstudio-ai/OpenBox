import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LandingPreview } from "./LandingPreview"
import { useStart } from "./useStart"

export function LandingHero() {
  const { t } = useTranslation("landing")
  const start = useStart()

  return (
    <section id="top" className="landing-wrap landing-hero">
      <div>
        <p className="landing-eyebrow">{t("hero.eyebrow")}</p>
        <h1>
          {t("hero.title")}
          <br />
          {t("hero.titleTail")}
        </h1>
        <p className="landing-lede">{t("hero.description")}</p>
        <div className="landing-actions">
          <button type="button" className="landing-button landing-primary" onClick={start}>
            {t("start")}
          </button>
          <a className="landing-button" href="#download">
            <Download size={17} aria-hidden />
            {t("download.heroButton")}
          </a>
        </div>
      </div>
      <LandingPreview />
    </section>
  )
}
