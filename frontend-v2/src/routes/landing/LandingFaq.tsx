import { ChevronDown } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LandingSection } from "./LandingSection"

export function LandingFaq() {
  const { t } = useTranslation("landing")
  const items = t("faq.items", { returnObjects: true }) as { q: string; a: string }[]

  return (
    <LandingSection id="faq" eyebrow={t("nav.faq")} title={t("faq.title")} className="landing-faq">
      <div>
        {items.map(({ q, a }) => (
          <details key={q}>
            <summary>
              {q}
              <ChevronDown size={16} aria-hidden />
            </summary>
            <p>{a}</p>
          </details>
        ))}
      </div>
    </LandingSection>
  )
}
