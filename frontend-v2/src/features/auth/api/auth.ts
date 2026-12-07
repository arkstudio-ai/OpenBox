// Auth mutations + the shared post-sign-in completion flow. Components never
// fetch directly — they call these hooks (ENGINEERING_SPEC §7).
import { useCallback } from "react"
import i18n from "@/shared/i18n"
import { recordLegalConsent } from "@/shared/legal/consent"
import { useMutation, useQuery } from "@tanstack/react-query"
import { useLocation, useNavigate } from "react-router"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { useAppearanceStore } from "@/shared/appearance/store"
import { paths } from "@/shared/router/paths"
import { stateReturnPath } from "@/shared/router/returnPath"
import type { AuthUser, UserPreferences } from "@/shared/types/api"
import { takeReturnPath, type LogtoResult, type SsoScreen } from "@/features/auth/lib/logto"
import { getLogtoConfig, getRegistrationEnabled, type LogtoConfig } from "@/shared/api/logto"

export interface LoginBody {
  username: string
  password: string
}
export interface RegisterBody {
  /** Omitted for an e-mail sign-up: the server derives the account name. */
  username?: string
  password: string
  email?: string
  coupon_code?: string
  reseller_referral?: string
}
export interface AuthResponse {
  access_token: string
  token_type?: string
  user: AuthUser
}

export function useLogin() {
  return useMutation({
    mutationFn: (body: LoginBody) => http.post<AuthResponse>("/api/auth/login", body),
  })
}

export function useRegister() {
  return useMutation({
    mutationFn: (body: RegisterBody) => http.post<AuthResponse>("/api/auth/register", body),
  })
}

/** Public Logto config, or null when SSO is off. Cached — config rarely moves. */
export function useLogtoConfig() {
  return useQuery<LogtoConfig | null>({
    queryKey: ["logto-config"],
    queryFn: getLogtoConfig,
    staleTime: Infinity,
    retry: false,
  })
}

/** False on a deployment whose accounts are created by ops; true while unknown. */
export function useRegistrationEnabled(): boolean {
  const { data } = useQuery<boolean>({
    queryKey: ["registration-enabled"],
    queryFn: getRegistrationEnabled,
    staleTime: Infinity,
    retry: false,
  })
  return data !== false
}

/** Always show the local policy notice before handing control to hosted SSO. */
export function useSsoEntry(screen: SsoScreen = "sign_in") {
  const navigate = useNavigate()
  const local = screen === "register" ? paths.register : paths.login
  return useCallback(() => navigate(local), [navigate, local])
}

/**
 * Post-sign-in flow shared by login, register and the SSO callback:
 * seed the auth store, hydrate appearance from server prefs (best-effort),
 * then route into the app (honouring a `from` redirect target).
 */
export function useCompleteAuth() {
  const navigate = useNavigate()
  const location = useLocation()
  const from = stateReturnPath(location.state)

  return useCallback(
    async (result: AuthResponse | LogtoResult) => {
      await recordLegalConsent(i18n.language, result.access_token)
      useAuthStore.getState().setAuth(result.access_token, result.user)
      try {
        const prefs = await http.get<UserPreferences>("/api/auth/me/preferences")
        useAppearanceStore.getState().hydrateFromServer(prefs, result.user.id)
      } catch {
        // Appearance is best-effort; a prefs failure must not block sign-in.
      }
      // `from` is empty after an SSO round trip; the stashed copy carries it.
      const stored = takeReturnPath()
      navigate(from ?? stored ?? paths.app, { replace: true })
    },
    [navigate, from],
  )
}
