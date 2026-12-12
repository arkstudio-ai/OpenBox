import { RATIOS } from "./api"

export type SourceFacts = { seconds: number; duration: number; ratio: (typeof RATIOS)[number] }

/** The supported ratio closest to the picture, compared on a log scale so that
 *  portrait and landscape are treated alike. */
export function nearestRatio(width: number, height: number): (typeof RATIOS)[number] {
  const actual = Math.log(width / height)
  return [...RATIOS].sort((a, b) => distance(a, actual) - distance(b, actual))[0]
}

function distance(ratio: string, actual: number) {
  const [w, h] = ratio.split(":").map(Number)
  return Math.abs(Math.log(w / h) - actual)
}

/** Whole seconds of the source a template segment can use: 5 to 15. */
export function clipDuration(seconds: number) {
  return Math.min(15, Math.max(5, Math.floor(seconds)))
}

/** Reads length and picture size from a local video file without uploading it. */
export function probeSource(file: File): Promise<SourceFacts | null> {
  return new Promise((resolve) => {
    const video = document.createElement("video")
    const url = URL.createObjectURL(file)
    let finished = false
    const done = (facts: SourceFacts | null) => {
      if (finished) return
      finished = true
      URL.revokeObjectURL(url)
      resolve(facts)
    }
    video.preload = "metadata"
    video.muted = true
    video.onloadedmetadata = () => {
      const { duration, videoWidth, videoHeight } = video
      if (!Number.isFinite(duration) || !videoWidth || !videoHeight) return done(null)
      done({
        seconds: duration,
        duration: clipDuration(duration),
        ratio: nearestRatio(videoWidth, videoHeight),
      })
    }
    video.onerror = () => done(null)
    // Some files never report metadata; the author can still fill length and ratio by hand.
    setTimeout(() => done(null), 8000)
    video.src = url
  })
}
