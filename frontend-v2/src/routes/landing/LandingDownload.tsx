import { useQuery } from "@tanstack/react-query"
import { Download } from "lucide-react"
import { useTranslation } from "react-i18next"

import { androidDistribution, parseAndroidRelease } from "./androidRelease"

export function LandingDownload() {
  const { t, i18n } = useTranslation("landing")
  const language = i18n.resolvedLanguage ?? "zh-CN"
  const release = useQuery({
    queryKey: ["public-android-release"],
    queryFn: async ({ signal }) => {
      const response = await fetch(`${androidDistribution}/latest.json`, { signal, cache: "no-cache" })
      if (!response.ok) throw new Error("Android release unavailable")
      return parseAndroidRelease(await response.json())
    },
    retry: false,
    staleTime: 60_000,
  })
  const metadata = release.data
  return (
    <section id="download" className="landing-download">
      <div className="landing-wrap landing-download-layout">
        <div>
          <p className="landing-eyebrow">{t("download.app")}</p>
          <h2>{t("download.title")}</h2>
          <p className="landing-lede">{t("download.description")}</p>
        </div>
        <div className="landing-download-card">
          <div className="landing-download-title">
            <img width="44" height="44" src="/apple-touch-icon.png" alt="" />
            <div>
              <h3>{t("download.android")}</h3>
              {metadata && (
                <p>
                  {t("download.metadata", {
                    version: metadata.version,
                    size: new Intl.NumberFormat(language, { maximumFractionDigits: 1 }).format(
                      metadata.bytes / 1_000_000,
                    ),
                    date: new Intl.DateTimeFormat(language, { dateStyle: "medium", timeZone: "UTC" }).format(
                      new Date(metadata.publishedAt),
                    ),
                  })}
                </p>
              )}
            </div>
          </div>
          {metadata ? (
            <a
              href={`${androidDistribution}/BossIP-${metadata.version}-${metadata.build}.apk`}
              className="landing-button landing-primary"
            >
              <Download size={18} aria-hidden />
              {t("download.button")}
            </a>
          ) : release.isError ? (
            <div role="status" className="landing-download-status">
              <p>{t("download.unavailable")}</p>
              <button
                type="button"
                className="landing-button"
                onClick={() => void release.refetch()}
                disabled={release.isFetching}
              >
                {t("download.retry")}
              </button>
            </div>
          ) : (
            <p role="status" className="landing-download-status">
              {t("download.loading")}
            </p>
          )}
          <div className="landing-download-qr">
            <img
              width="112"
              height="112"
              loading="lazy"
              src="/landing-media/android-qr.png"
              alt={t("download.qrAlt")}
            />
            <div>
              <strong>{t("download.qr")}</strong>
              <p>{t("download.wechat")}</p>
            </div>
          </div>
          <p className="landing-install-note">{t("download.install")}</p>
          {metadata && (
            <details className="landing-checksum">
              <summary>{t("download.checksum")}</summary>
              <code>{metadata.sha256}</code>
            </details>
          )}
        </div>
      </div>
    </section>
  )
}
