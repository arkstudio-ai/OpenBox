// Feature namespaces load lazily. Common recovery/navigation copy is bundled
// with the app so a chunk failure or offline transition cannot break the error
// page's own labels while it tries to fetch another missing language chunk.
import i18n from "i18next"
import { initReactI18next } from "react-i18next"

export const SUPPORTED_LANGS = ["zh-CN", "en-US", "vi-VN"] as const
export type AppLanguage = (typeof SUPPORTED_LANGS)[number]

const LANG_KEY = "bossip:lang"

export function isAppLanguage(value: unknown): value is AppLanguage {
  return typeof value === "string" && (SUPPORTED_LANGS as readonly string[]).includes(value)
}

const commonModules = import.meta.glob<Record<string, unknown>>("../../locales/*/common.json", {
  eager: true,
  import: "default",
})
const bundledResources = Object.fromEntries(
  SUPPORTED_LANGS.map((lng) => [lng, { common: commonModules[`../../locales/${lng}/common.json`] }]),
)
const localeModules = import.meta.glob<{ default: Record<string, unknown> }>([
  "../../locales/*/*.json",
  "!../../locales/*/common.json",
])

const lazyBackend = {
  type: "backend" as const,
  init() {
    // no-op
  },
  read(lng: string, ns: string, callback: (err: unknown, data: unknown) => void) {
    const loader = localeModules[`../../locales/${lng}/${ns}.json`]
    if (!loader) {
      callback(new Error(`missing locale bundle ${lng}/${ns}`), null)
      return
    }
    loader().then(
      (mod) => callback(null, mod.default),
      (err) => callback(err, null),
    )
  },
}

export function detectInitialLanguage(): AppLanguage {
  const stored = localStorage.getItem(LANG_KEY)
  if (isAppLanguage(stored)) return stored
  const browserLanguage = navigator.language.toLowerCase().split("-")[0]
  if (browserLanguage === "zh") return "zh-CN"
  if (browserLanguage === "vi") return "vi-VN"
  return "en-US"
}

export function persistLanguage(lang: AppLanguage): void {
  localStorage.setItem(LANG_KEY, lang)
  document.documentElement.lang = lang
}

void i18n
  .use(lazyBackend)
  .use(initReactI18next)
  .init({
    lng: detectInitialLanguage(),
    fallbackLng: { "vi-VN": ["en-US"], default: [] },
    supportedLngs: [...SUPPORTED_LANGS],
    ns: ["common"],
    defaultNS: "common",
    resources: bundledResources,
    interpolation: { escapeValue: false },
    react: { useSuspense: true },
    partialBundledLanguages: true,
  })

export default i18n
