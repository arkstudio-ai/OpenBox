import { useTranslation } from "react-i18next"
import { ApiError } from "@/shared/api/http"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { useMediaText } from "../shared"

type WorkshopText = (key: string, values?: Record<string, string | number>) => string

export function useWorkshopText(): WorkshopText {
  const { tx } = useMediaText()
  return (key: string, values?: Record<string, string | number>) => tx(`workshop.${key}`, values)
}

export function sampleImageRole(t: WorkshopText, role: string, names?: Record<string, string>) {
  if (names?.[role]) return names[role]
  if (role === "hero_image") return t("heroImage")
  if (role === "product_image") return t("productImage")
  return t("sampleImageRole", { role })
}

function validationReason(message: string) {
  try {
    const issues: unknown = JSON.parse(message)
    const first = Array.isArray(issues) ? issues[0] : null
    return typeof first?.msg === "string" ? first.msg : ""
  } catch {
    return ""
  }
}

export function useWorkshopErrorMessage() {
  const { t } = useTranslation("errors")
  const fallback = useApiErrorMessage()
  const reasonText = (reason: string) => {
    const detail = reason.trim().replace(/^Value error, /, "")
    return t(`workshopDetails.${detail}`, { defaultValue: detail, nsSeparator: false })
  }
  return (error: unknown) => {
    if (typeof error === "string") return reasonText(error)
    if (error instanceof ApiError) {
      if (error.code === "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH") {
        const { line_number, prompt_line, script_line } = error.meta
        if (typeof line_number === "number") {
          const missing = t("workshopDialogueMissing")
          return t("workshopDialogueMismatch", {
            line: line_number,
            prompt: typeof prompt_line === "string" ? prompt_line : missing,
            script: typeof script_line === "string" ? script_line : missing,
          })
        }
      }
      if (error.code.startsWith("MOTION_WORKSHOP_")) {
        const reason = error.message.trim() === error.code ? "" : reasonText(error.message)
        const byCode = t(error.code, { defaultValue: "", detail: reason })
        if (byCode) return byCode
        if (reason) return reason
      }
      if (error.code === "HTTP_422") {
        const reason = validationReason(error.message)
        if (reason) return reasonText(reason)
      }
    }
    return fallback(error)
  }
}
