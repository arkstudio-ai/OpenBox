import { Check, Clock3, Film, Image, List, Scissors } from "lucide-react"
import { useTranslation } from "react-i18next"

const entryIcons = [Film, Scissors, Image, List]
const stateIcons = [Check, Image, Clock3]

export function LandingPreview() {
  const { t } = useTranslation("landing")
  const items = t("phone.items", { returnObjects: true }) as string[]
  const states = t("phone.states", { returnObjects: true }) as string[]
  const notes = t("phone.notes", { returnObjects: true }) as string[]

  return (
    <div className="landing-preview" aria-label={t("phone.preview")}>
      <div className="landing-phone">
        <p>{t("phone.greeting")}</p>
        <strong>{t("phone.account")}</strong>
        <p className="landing-phone-label">{t("phone.create")}</p>
        <ul>
          {items.map((label, index) => {
            const Icon = entryIcons[index]
            return (
              <li key={label}>
                <Icon size={17} aria-hidden />
                {label}
              </li>
            )
          })}
        </ul>
        <div className="landing-phone-autopilot">
          <Clock3 size={15} aria-hidden />
          {t("phone.autopilot")}
        </div>
        <p className="landing-phone-label">{t("phone.recent")}</p>
        <div className="landing-phone-recent">
          <img src="/api/media-templates/sample/product_story/cover" alt="" width={45} height={45} />
          <span>
            {notes[0]}
            <small>{states[0]}</small>
          </span>
        </div>
        <div className="landing-phone-recent">
          <img src="/landing-media/signature-plate.jpg" alt="" width={45} height={45} />
          <span>
            {notes[1]}
            <small>{states[1]}</small>
          </span>
        </div>
      </div>
      <ul className="landing-preview-states">
        {states.map((state, index) => {
          const Icon = stateIcons[index]
          return (
            <li key={state}>
              <span className="landing-icon">
                <Icon size={18} aria-hidden />
              </span>
              <div>
                <strong>{state}</strong>
                <p>{notes[index]}</p>
              </div>
            </li>
          )
        })}
        <li className="landing-preview-label">{t("phone.preview")}</li>
      </ul>
    </div>
  )
}
