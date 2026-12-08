import { useEffect, useState } from "react"

/** How often a live value is recomputed. What it shows is a pure function of
 *  a server timestamp, so this only decides how smooth it looks — a reload
 *  recomputes it from scratch and lands in the same place. */
const TICK_MS = 1000

/** The current time, refreshed every second while `active`. */
export function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const id = window.setInterval(() => setNow(Date.now()), TICK_MS)
    return () => window.clearInterval(id)
  }, [active])
  return now
}
