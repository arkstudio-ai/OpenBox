import { useMutation } from "@tanstack/react-query"
import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"

import { androidDistribution, type AndroidRelease } from "./androidRelease"

const ossOrigin = "https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com"

/** A download fails once a request, or the package body, goes this long without progress. */
export const androidDownloadStallMs = 30_000

/**
 * Times out stalls rather than the whole download: a large package on a slow
 * network may take minutes, but it keeps delivering bytes.
 */
function stallGuard() {
  const controller = new AbortController()
  let fail: (error: Error) => void = () => {}
  const stalled = new Promise<never>((_, reject) => {
    fail = reject
  })
  stalled.catch(() => {})
  let timer: ReturnType<typeof setTimeout> | undefined
  const progress = () => {
    clearTimeout(timer)
    timer = setTimeout(() => {
      const error = new Error("Android download stalled")
      controller.abort(error)
      fail(error)
    }, androidDownloadStallMs)
  }
  progress()
  return {
    signal: controller.signal,
    progress,
    /** Every await goes through here, so a stall rejects even if the step ignores the signal. */
    within: <T,>(step: Promise<T>) => Promise.race([step, stalled]),
    done: () => clearTimeout(timer),
  }
}

async function readPackage(response: Response, guard: ReturnType<typeof stallGuard>): Promise<Blob> {
  const reader = response.body?.getReader()
  if (!reader) return guard.within(response.blob())
  const chunks: BlobPart[] = []
  try {
    for (;;) {
      const { done, value } = await guard.within(reader.read())
      if (done) return new Blob(chunks)
      chunks.push(value)
      guard.progress()
    }
  } catch (error) {
    void reader.cancel().catch(() => {})
    throw error
  }
}

export function AndroidDownloadButton({
  metadata,
  className,
}: {
  metadata: AndroidRelease
  className: string
}) {
  const { t } = useTranslation("landing")
  const filename = `BossIP-${metadata.version}-${metadata.build}.${metadata.format}`
  const download = useMutation({
    mutationFn: async () => {
      const guard = stallGuard()
      let apk: Blob
      try {
        const signature = await guard.within(
          fetch(`${androidDistribution}/authorization?filename=${encodeURIComponent(filename)}`, {
            cache: "no-store",
            signal: guard.signal,
          }),
        )
        if (!signature.ok) throw new Error("Android download authorization unavailable")
        const { url, headers } = (await guard.within(signature.json())) as {
          url: string
          headers: Record<string, string>
        }
        if (url !== `${ossOrigin}/android/${filename}`) throw new Error("Invalid Android download URL")

        guard.progress()
        const response = await guard.within(
          fetch(url, { headers, credentials: "omit", redirect: "error", signal: guard.signal }),
        )
        if (!response.ok) throw new Error("Android download unavailable")
        apk = await readPackage(response, guard)
      } finally {
        guard.done()
      }
      if (apk.size !== metadata.bytes) throw new Error("Incomplete Android download")

      const objectUrl = URL.createObjectURL(apk)
      const link = document.createElement("a")
      link.href = objectUrl
      link.download = filename
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)
    },
  })
  const icon = <Download size={18} aria-hidden />
  if (metadata.format === "zip") {
    return (
      <a href={`${androidDistribution}/${filename}`} className={className}>
        {icon}
        {t("download.button")}
      </a>
    )
  }

  return (
    <>
      <button
        type="button"
        className={className}
        onClick={() => download.mutate()}
        disabled={download.isPending}
        aria-busy={download.isPending}
      >
        {icon}
        {t(download.isPending ? "download.downloading" : "download.button")}
      </button>
      {download.isError && <p role="alert">{t("download.failed")}</p>}
    </>
  )
}
