import { BookOpen, FolderOpen, Mic, Monitor } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LandingSection } from "./LandingSection"

const icons = [Monitor, BookOpen, FolderOpen, Mic]

export function LandingCapabilities() {
  const { t } = useTranslation("landing")
  const items = t("capabilities.items", { returnObjects: true }) as { title: string; body: string }[]
  return (
    <LandingSection title={t("capabilities.title")}>
      <div className="landing-capabilities">
        {items.map(({ title, body }, index) => {
          const Icon = icons[index]
          return (
            <article key={title} className="landing-card">
              <span className="landing-icon">
                <Icon size={18} aria-hidden />
              </span>
              <h3>{title}</h3>
              <p>{body}</p>
            </article>
          )
        })}
      </div>
    </LandingSection>
  )
}
