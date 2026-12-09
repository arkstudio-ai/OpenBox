import { useCallback } from "react"
import { useTranslation } from "react-i18next"
import { ApiError } from "@/shared/api/http"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"

/**
 * Maps auth failures to friendly copy. Coded refusals (a taken e-mail address
 * and a taken account name are both 409) use the copy for their code. A reply
 * with only a `detail` string, from an older server or a sign-in provider, is
 * recognised by status: 401 → "wrong credentials", 409 → "user exists".
 */
export function useAuthErrorMessage() {
  const generic = useApiErrorMessage()
  const { t } = useTranslation("errors")
  return useCallback(
    (err: unknown): string => {
      if (err instanceof ApiError && err.code === `HTTP_${err.status}`) {
        if (err.status === 401) return t("AUTH_INVALID_CREDENTIALS")
        if (err.status === 409) return t("AUTH_USER_EXISTS")
      }
      return generic(err)
    },
    [generic, t],
  )
}
