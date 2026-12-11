// Composer attachments. Preferred route: browser → OSS on a presigned PUT
// (bytes never squeeze through the backend or the sandbox tunnel; the desktop
// pulls from OSS when the message is sent). When OSS isn't configured the
// backend answers 503 and we fall back to the legacy chunked upload straight
// into the sandbox. Either way the sent message carries sandbox paths.
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react"
import { env } from "@/shared/config/env"
import { discardTicketOnFailure, inUploadSlot } from "@/shared/api/assets"
import { ApiError } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { completeAsset, createAsset, putToOss } from "../api/assets"
import type { AttachableResource } from "../lib/resource-ref"

export interface PendingAttachment {
  id: string
  name: string
  size: number
  mime: string
  status: "uploading" | "done" | "error"
  /** 0..1 while uploading to OSS. */
  progress: number
  /** Object URL for image thumbnails in the composer strip. */
  preview?: string
  /** Where the file lands in the sandbox (message contract). */
  path?: string
  /** file_assets id when the OSS route was used. */
  assetId?: string
  /** Why the upload failed; an ApiError carries the server's reason. */
  error?: unknown
}

let seq = 0

/** Give clipboard/drop payloads a real filename — screenshots arrive nameless
 *  as `image/png` blobs, so the sandbox needs something to land them under. */
function withNames(files: File[]): File[] {
  const ts = Date.now()
  return files.map((file, i) => {
    if (file.name.trim()) return file
    const image = file.type.startsWith("image/")
    const prefix = image ? "pasted-image" : "pasted-file"
    const ext = image ? "png" : "bin"
    const suffix = files.length > 1 ? `-${i + 1}` : ""
    return new File([file], `${prefix}-${ts}${suffix}.${ext}`, {
      type: file.type,
      lastModified: file.lastModified,
    })
  })
}

/** Legacy route: chunked upload through the backend into the sandbox. */
async function uploadViaSandbox(containerId: string, file: File): Promise<{ path: string }> {
  const form = new FormData()
  form.append("file", file)
  const token = useAuthStore.getState().accessToken
  const res = await fetch(`${env.apiBase}/api/containers/${containerId}/files/upload`, {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
    credentials: "include",
  })
  if (!res.ok) throw new Error(await res.text())
  return (await res.json()) as { path: string }
}

interface UploadOptions {
  enabled?: boolean
  allowSandboxFallback?: boolean
}

export function useAttachments(containerId: string | null, sessionId?: string | null, {
  enabled = true, allowSandboxFallback = true,
}: UploadOptions = {}) {
  const [items, setItems] = useState<PendingAttachment[]>([])
  // Removed while waiting for an upload slot: never opened.
  const withdrawn = useRef(new Set<string>())
  const itemsRef = useRef(items)
  useEffect(() => {
    itemsRef.current = items
  }, [items])

  // Desktop availability only affects the legacy fallback, including while a ticket is pending.
  const fallbackContainer = useRef(containerId)
  useLayoutEffect(() => { fallbackContainer.current = containerId }, [containerId])

  const uploadScope = useRef({ sessionId, enabled, allowSandboxFallback })
  useLayoutEffect(() => {
    const scope = { sessionId, enabled, allowSandboxFallback }
    uploadScope.current = scope
    // A pending response or an old file-picker callback must not revive an
    // upload after the audience changes or the composer is removed.
    return () => { scope.enabled = false }
  }, [sessionId, enabled, allowSandboxFallback])

  // Object URLs live until the hook unmounts; cheap and simple.
  const previewsRef = useRef<string[]>([])
  useEffect(
    () => () => {
      for (const url of previewsRef.current) URL.revokeObjectURL(url)
    },
    [],
  )

  const addFiles = useCallback(
    (input: File[]) => {
      const isCurrent = () => enabled && uploadScope.current.enabled
        && uploadScope.current.sessionId === sessionId && uploadScope.current.allowSandboxFallback === allowSandboxFallback
      if (!isCurrent() || input.length === 0) return
      const files = withNames(input)
      for (const file of files) {
        const id = `att-${++seq}`
        const mime = file.type || "application/octet-stream"
        let preview: string | undefined
        if (mime.startsWith("image/")) {
          preview = URL.createObjectURL(file)
          previewsRef.current.push(preview)
        }
        setItems((list) => [
          ...list,
          { id, name: file.name, size: file.size, mime, status: "uploading", progress: 0, preview },
        ])
        const patch = (update: Partial<PendingAttachment>) =>
          setItems((list) => list.map((a) => (a.id === id ? { ...a, ...update } : a)))

        // A file waiting for its slot shows 0%.
        void inUploadSlot(async () => {
          if (withdrawn.current.has(id)) return
          try {
            if (!isCurrent()) throw new Error("Composer changed")
            const ticket = await createAsset(file.name, mime, file.size, sessionId)
            const info = await discardTicketOnFailure(ticket.id, async () => {
              if (!isCurrent()) throw new Error("Composer changed")
              await putToOss(ticket, file, (fraction) => patch({ progress: fraction }))
              return completeAsset(ticket.id)
            })
            patch({ status: "done", progress: 1, path: info.sandboxPath, assetId: info.id, name: info.name })
          } catch (err) {
            // 503 = OSS transfer not configured → legacy sandbox upload.
            const desktop = fallbackContainer.current
            if (err instanceof ApiError && err.status === 503 && desktop && isCurrent() && allowSandboxFallback) {
              try {
                const data = await uploadViaSandbox(desktop, file)
                patch({ status: "done", progress: 1, path: data.path })
                return
              } catch {
                // fall through to the error state
              }
            }
            patch({ status: "error", error: err })
          }
        })
      }
    },
    [sessionId, enabled, allowSandboxFallback],
  )

  /** Pin something that already lives in OSS — a pick from the resource
   *  centre. No transfer happens: the bytes are there, the message just has
   *  to name them, and the backend pulls them into the sandbox on send. */
  const addResource = useCallback((resource: AttachableResource) => {
    setItems((list) =>
      list.some((a) => a.assetId === resource.id)
        ? list
        : [
            ...list,
            {
              id: `att-${++seq}`,
              name: resource.name,
              size: resource.size,
              mime: resource.mime,
              status: "done",
              progress: 1,
              preview: resource.kind === "image" ? resource.url : undefined,
              path: resource.sandboxPath,
              assetId: resource.id,
            },
          ],
    )
  }, [])

  const remove = useCallback((id: string) => {
    withdrawn.current.add(id)
    setItems((list) => list.filter((a) => a.id !== id))
  }, [])

  const clear = useCallback(() => setItems([]), [])
  const restore = useCallback((saved: PendingAttachment[]) => {
    setItems((current) => [...saved, ...current.filter((item) => !saved.some((old) => old.id === item.id))])
  }, [])

  /** Appends landed sandbox paths to the outgoing message text. */
  const decorate = useCallback((text: string): string => {
    const paths = itemsRef.current.filter((a) => a.status === "done" && a.path).map((a) => a.path)
    if (paths.length === 0) return text
    return `${text}\n\n[attachments]\n${paths.map((p) => `- ${p}`).join("\n")}`
  }, [])

  /** OSS asset ids for the prompt body — the backend pulls them into the
   *  sandbox before the agent starts and pins file parts on the message. */
  const assetIds = useCallback(
    (): string[] =>
      itemsRef.current.filter((a) => a.status === "done" && a.assetId).map((a) => a.assetId as string),
    [],
  )

  const uploading = items.some((a) => a.status === "uploading")
  const failed = items.some((a) => a.status === "error")
  return { items, addFiles, addResource, remove, clear, restore, decorate, assetIds, uploading, failed }
}
