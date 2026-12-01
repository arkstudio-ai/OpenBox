import { useSyncExternalStore } from "react"
import { wsClient } from "@/shared/ws/client"

function subscribe(onChange: () => void) {
  const opened = wsClient.on("__connected", onChange)
  const closed = wsClient.on("__disconnected", onChange)
  return () => {
    opened()
    closed()
  }
}

const passive = () => () => undefined
const connected = () => wsClient.connected

/** Events deliver progress and final state. Keep a slow repair read while
 * connected, and restore responsive HTTP catch-up if the transport drops. */
export function useChatPollInterval(active: boolean, { online = 15_000, offline = 1_000 }: {
  online?: number | false
  offline?: number
} = {}): number | false {
  const socketConnected = useSyncExternalStore(active ? subscribe : passive, connected)
  return active && (socketConnected ? online : offline)
}
