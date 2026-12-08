import { LandingTopbar } from "./LandingTopbar"
import { LandingHero } from "./LandingHero"
import { LandingCapabilities } from "./LandingCapabilities"
import { LandingVideo, LandingPoster } from "./LandingMedia"
import { LandingAutopilot } from "./LandingAutopilot"
import { LandingDownload } from "./LandingDownload"
import { LandingFaq } from "./LandingFaq"
import { LandingOutro } from "./LandingOutro"
import "./landing.css"

export default function LandingRoute() {
  return (
    <div className="landing-page">
      <LandingTopbar />
      <main>
        <LandingHero />
        <LandingVideo />
        <LandingPoster />
        <LandingAutopilot />
        <LandingCapabilities />
        <LandingDownload />
        <LandingFaq />
        <LandingOutro />
      </main>
    </div>
  )
}
