// Auth token state. Access token lives in memory only; the refresh token is
// an HttpOnly cookie owned by the backend (ported from v1 — keep it this way).
import { create } from "zustand"
import { env } from "@/shared/config/env"
import type { AuthUser } from "@/shared/types/api"

interface AuthState {
  accessToken: string | null
  user: AuthUser | null
  isAuthenticated: boolean
  isLoading: boolean
  setAuth: (token: string, user: AuthUser | null) => void
  clearAuth: () => void
  setLoading: (loading: boolean) => void
}

// Demo build: every seat of an enterprise signs in as the same account, so the
// token cannot tell them apart. The sign-in response names the seat; the browser
// remembers it here and re-attaches it after each silent refresh.
const SEAT_KEY = "demo:seat"

function withSeat(user: AuthUser | null): AuthUser | null {
  if (!user?.demo) return user
  try {
    if (user.demo.seat) {
      localStorage.setItem(SEAT_KEY, JSON.stringify({ id: user.id, seat: user.demo.seat, login: user.demo.login }))
      return user
    }
    const kept = JSON.parse(localStorage.getItem(SEAT_KEY) ?? "null") as
      | { id: string; seat: number; login?: string }
      | null
    if (kept?.id === user.id) return { ...user, demo: { ...user.demo, seat: kept.seat, login: kept.login } }
  } catch {
    // Storage is a convenience; the label falls back to the main account.
  }
  return { ...user, demo: { ...user.demo, seat: 1, login: `${user.username}-1` } }
}

export const useAuthStore = create<AuthState>((set) => ({
  accessToken: null,
  user: null,
  isAuthenticated: false,
  isLoading: true, // stays true until the first refresh attempt settles
  setAuth: (token, user) =>
    set({ accessToken: token, user: withSeat(user), isAuthenticated: true, isLoading: false }),
  clearAuth: () => set({ accessToken: null, user: null, isAuthenticated: false, isLoading: false }),
  setLoading: (loading) => set({ isLoading: loading }),
}))

// ── Refresh with mutex: concurrent 401s trigger exactly one refresh ──
let refreshPromise: Promise<string | null> | null = null

export function refreshAccessToken(): Promise<string | null> {
  refreshPromise ??= doRefresh().finally(() => {
    refreshPromise = null
  })
  return refreshPromise
}

async function doRefresh(): Promise<string | null> {
  try {
    const resp = await fetch(`${env.apiBase}/api/auth/refresh`, {
      method: "POST",
      credentials: "include",
    })
    if (!resp.ok) {
      useAuthStore.getState().clearAuth()
      return null
    }
    const data = (await resp.json()) as { access_token: string }
    const token = data.access_token
    const meResp = await fetch(`${env.apiBase}/api/auth/me`, {
      headers: { Authorization: `Bearer ${token}` },
    })
    const user = meResp.ok ? ((await meResp.json()) as AuthUser) : null
    useAuthStore.getState().setAuth(token, user)
    return token
  } catch {
    useAuthStore.getState().clearAuth()
    return null
  }
}
