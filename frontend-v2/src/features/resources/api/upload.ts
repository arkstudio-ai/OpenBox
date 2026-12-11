// Uploading into the resource centre: open a ticket, PUT the bytes straight
// to OSS, then have the backend verify the object landed. The bytes never
// pass through the API — see backend/api/assets.py.
import { discardTicketOnFailure, inUploadSlot } from "@/shared/api/assets"
import { http } from "@/shared/api/http"
import { putToStorage } from "@/shared/api/upload"
import type { Resource } from "@/features/resources/types"

interface UploadTicket {
  id: string
  name: string
  sandboxPath: string
  putUrl: string
  headers: Record<string, string>
}

/** Bytes → OSS → verified row, in one of the tab's upload slots. `onProgress`
 *  runs for the transfer only; a file waiting for its slot stays at 0. */
export function uploadResource(
  file: File,
  projectId: string | null,
  onProgress: (fraction: number) => void,
): Promise<Resource> {
  return inUploadSlot(async () => {
    const ticket = await http.post<UploadTicket>("/api/assets", {
      name: file.name,
      mime: file.type || "application/octet-stream",
      size: file.size,
      project_id: projectId ?? undefined,
    })
    return discardTicketOnFailure(ticket.id, async () => {
      await putToStorage(ticket, file, onProgress)
      return http.post<Resource>(`/api/assets/${ticket.id}/complete`)
    })
  })
}
