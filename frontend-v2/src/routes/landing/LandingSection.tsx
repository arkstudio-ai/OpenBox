import type { ReactNode } from "react"

type SectionProps = {
  id?: string
  eyebrow?: string
  title: string
  description?: string
  children: ReactNode
  className?: string
}

export function LandingSection({ id, eyebrow, title, description, children, className }: SectionProps) {
  return (
    <section id={id} className={`landing-wrap landing-section ${className ?? ""}`}>
      <header className="landing-section-head">
        {eyebrow && <p className="landing-eyebrow">{eyebrow}</p>}
        <h2>{title}</h2>
        {description && <p className="landing-lede">{description}</p>}
      </header>
      {children}
    </section>
  )
}
