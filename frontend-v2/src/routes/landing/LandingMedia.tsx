import { Check, Image } from "lucide-react"
import { useTranslation } from "react-i18next"
import { LandingSection } from "./LandingSection"

const storyTemplates = ["product_story", "shortcut_story", "silk_road"]
const imageTemplates = [
  { src: "/landing-media/signature-plate.jpg", width: 1120, height: 1400 },
  { src: "/landing-media/menu-prices.jpg", width: 1120, height: 1400 },
]

export function LandingVideo() {
  const { t } = useTranslation("landing")
  const names = t("video.names", { returnObjects: true }) as string[]
  const features = t("video.features", { returnObjects: true }) as string[]

  return (
    <LandingSection
      id="video"
      eyebrow={t("nav.video")}
      title={t("video.title")}
      description={t("video.description")}
    >
      <div className="landing-video-layout">
        <div className="landing-gallery">
          <h3>{t("video.gallery")}</h3>
          <div className="landing-video-grid">
            {storyTemplates.map((id, index) => (
              <figure key={id}>
                {/* These are the existing story-ad template samples shown in the catalog. */}
                <video
                  controls
                  playsInline
                  preload="none"
                  poster={`/api/media-templates/sample/${id}/cover`}
                  src={`/api/media-templates/sample/${id}/video`}
                  aria-label={names[index]}
                />
                <figcaption>{names[index]}</figcaption>
              </figure>
            ))}
          </div>
        </div>
        <ul className="landing-checklist">
          {features.map((feature) => (
            <li key={feature}>
              <Check size={18} aria-hidden />
              {feature}
            </li>
          ))}
        </ul>
      </div>
    </LandingSection>
  )
}

export function LandingPoster() {
  const { t } = useTranslation("landing")
  const names = t("poster.names", { returnObjects: true }) as string[]
  const steps = t("poster.steps", { returnObjects: true }) as string[]

  return (
    <LandingSection
      id="poster"
      eyebrow={t("nav.poster")}
      title={t("poster.title")}
      description={t("poster.description")}
    >
      <ol className="landing-poster-steps">
        {steps.map((step, index) => (
          <li key={step}>
            <span className="landing-icon" aria-hidden>
              {index + 1}
            </span>
            {step}
          </li>
        ))}
      </ol>
      <div className="landing-gallery">
        <h3>
          <Image size={19} aria-hidden />
          {t("poster.gallery")}
        </h3>
        <div className="landing-image-grid">
          {imageTemplates.map((template, index) => (
            <figure key={template.src}>
              <img {...template} loading="lazy" alt={names[index]} />
              <figcaption>{names[index]}</figcaption>
            </figure>
          ))}
        </div>
      </div>
    </LandingSection>
  )
}
