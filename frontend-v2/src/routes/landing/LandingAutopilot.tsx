import { Clock3, Monitor, QrCode } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LandingSection } from "./LandingSection"

export function LandingAutopilot() {
  const { t } = useTranslation("landing")
  const names = t("video.names", { returnObjects: true }) as string[]

  return (
    <div className="landing-autopilot-shell">
      <LandingSection
        id="autopilot"
        eyebrow={t("nav.autopilot")}
        title={t("autopilot.title")}
        description={t("autopilot.description")}
      >
        <div className="landing-pair">
          <section className="landing-card">
            <h3>
              <Clock3 size={18} aria-hidden />
              {t("autopilot.settings")}
            </h3>
            <dl className="landing-schedule">
              <dt>{t("autopilot.schedule")}</dt>
              <dd>
                <span className="active">{t("autopilot.daily")}</span>
                <span>{t("autopilot.weekday")}</span>
                <span>{t("autopilot.weekly")}</span>
                <span>10:00</span>
              </dd>
              <dt>{t("autopilot.action")}</dt>
              <dd>
                <span>{t("autopilot.only")}</span>
                <span className="active">{t("autopilot.publish")}</span>
              </dd>
              <dt>{t("autopilot.cap")}</dt>
              <dd>
                <span>{t("autopilot.points")}</span>
              </dd>
            </dl>
          </section>
          <section className="landing-card">
            <h3>{t("autopilot.history")}</h3>
            <ul className="landing-runs">
              {names.map((name, index) => (
                <li key={name}>
                  <span>{name}</span>
                  <small>{t(index === 2 ? "autopilot.ready" : "autopilot.published")}</small>
                </li>
              ))}
            </ul>
          </section>
        </div>
        <div className="landing-pair">
          <article className="landing-publish">
            <QrCode size={20} aria-hidden />
            <div>
              <h3>{t("autopilot.scan")}</h3>
              <p>{t("autopilot.scanDetail")}</p>
            </div>
          </article>
          <article className="landing-publish">
            <Monitor size={20} aria-hidden />
            <div>
              <h3>{t("autopilot.desktop")}</h3>
              <p>{t("autopilot.desktopDetail")}</p>
            </div>
          </article>
        </div>
      </LandingSection>
    </div>
  )
}
