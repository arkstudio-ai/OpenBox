import { useMutation } from "@tanstack/react-query"
import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"

import { androidDistribution, type AndroidRelease } from "./androidRelease"

const ossOrigin = "https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com"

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
      const signature = await fetch(
        `${androidDistribution}/authorization?filename=${encodeURIComponent(filename)}`,
        { cache: "no-store" },
      )
      if (!signature.ok) throw new Error("Android download authorization unavailable")
      const { url, headers } = (await signature.json()) as { url: string; headers: Record<string, string> }
      if (url !== `${ossOrigin}/android/${filename}`) throw new Error("Invalid Android download URL")

      const response = await fetch(url, { headers, credentials: "omit", redirect: "error" })
      if (!response.ok) throw new Error("Android download unavailable")
      const apk = await response.blob()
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
