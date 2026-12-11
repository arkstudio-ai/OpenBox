// Trading an asset id for a fresh preview URL is not a chat concern: any
// feature that surfaces a produced file needs it, and presigned GETs expire so
// nobody can hold a URL. Every feature that uploads (chat, the resource centre,
// voice, Light productions) also shares the rules for upload tickets below.
// Lives in shared rather than in one feature because features must not import
// from each other (§4.1).
import { useQuery } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"

export interface AssetUrl {
  url: string
  mime: string
  name: string
  size: number
}

/** Uploads one tab runs at once; the others wait their turn. The server lets a
 *  person hold 50 upload tickets open in a workspace (OPEN_UPLOAD_CAP in
 *  backend/assets/uploads.py) and refuses the next with 429, so a large
 *  selection must not open them all together. */
export const PARALLEL_UPLOADS = 4
let uploadsRunning = 0
const uploadsWaiting: Array<() => void> = []

/** Run one upload, from opening its ticket to confirming it, in one of the
 *  tab's {@link PARALLEL_UPLOADS} slots. */
export async function inUploadSlot<T>(upload: () => Promise<T>): Promise<T> {
  if (uploadsRunning < PARALLEL_UPLOADS) uploadsRunning++
  else await new Promise<void>((resolve) => { uploadsWaiting.push(resolve) })
  try {
    return await upload()
  } finally {
    // Hand the slot straight to the next upload, or give it back.
    const next = uploadsWaiting.shift()
    if (next) next()
    else uploadsRunning--
  }
}

/** Run what follows opening an upload ticket (the PUT, then /complete). If any
 *  of it fails, delete the ticket, best effort: an unconfirmed ticket holds one
 *  of the person's open uploads until its link expires six hours later.
 *  `options` carries the request's workspace when it may have changed since. */
export async function discardTicketOnFailure<T>(ticketId: string, steps: () => Promise<T>,
  options?: RequestInit): Promise<T> {
  try {
    return await steps()
  } catch (error) {
    void http.delete(`/api/assets/${ticketId}`, options).catch(() => undefined)
    throw error
  }
}

export function useAssetUrl(assetId: string | null | undefined) {
  const userId = useAuthStore((s) => s.user?.id ?? "anonymous")
  return useQuery({
    queryKey: ["asset-url", userId, assetId ?? "none"] as const,
    queryFn: () => http.get<AssetUrl>(`/api/assets/${assetId}/url`),
    enabled: !!assetId,
    // Presigned GETs live an hour; refresh well inside that.
    staleTime: 40 * 60_000,
    retry: 1,
  })
}
