import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useAuthStore } from "./auth-store"
import { ApiError, http, requestBlob } from "./http"
import type { GptQuota } from "./billing"

const prefix = "/api/reseller"

export interface ResellerProfile {
  member_id: string
  reseller_id: string
  reseller_name: string
  role: "admin" | "sales"
  max_discount_bps: number
  contract_ends_at: string
}

export interface ResellerCustomer {
  workspace_id: string
  workspace_name: string
  sales_member_id: string | null
  plan_id: "free" | "pro" | "max"
  ends_at: string | null
  video_balance: string
  video_credits_used_30d: string
  gpt_quota: GptQuota
}

export interface ResellerSale {
  id: string
  username: string
  status: "active" | "disabled"
  max_discount_bps: number
}

export interface ResellerSalesInvitation {
  id: string
  target: string
  max_discount_bps: number
  expires_at: string
}

export interface ResellerCoupon {
  id: string
  code: string
  scope: "subscription" | "topup"
  plan_id: "pro" | "max" | null
  discount_bps: number
  status: "active" | "used" | "expired" | "revoked"
  issuer_member_id: string | null
  expires_at: string
  checkout_path: string
}

export interface ResellerCommission {
  order_id: string
  sales_member_id: string | null
  amount_fen: number
  status: "pending" | "available" | "settled" | "reversed"
  paid_at: string
  available_at: string
}

export interface ResellerStatement {
  id: string
  month: string
  total_fen: number
  period_closed: boolean
  generated_at: string
  invoice_number: string | null
  invoice_received_at: string | null
  paid_at: string | null
  payment_reference: string | null
}

interface Page<T> {
  items: T[]
  page: number
  page_size: number
  total: number
}

type Collections = {
  customers: ResellerCustomer
  members: ResellerSale
  coupons: ResellerCoupon
  commissions: ResellerCommission
  statements: ResellerStatement
}

function useResellerKey() {
  const userId = useAuthStore((state) => state.user?.id)
  return ["reseller", userId] as const
}

export function useResellerProfile() {
  const key = useResellerKey()
  return useQuery({
    queryKey: [...key, "profile"],
    enabled: Boolean(key[1]),
    retry: false,
    staleTime: 15_000,
    queryFn: async () => {
      try {
        return await http.get<ResellerProfile>(`${prefix}/me`)
      } catch (error) {
        if (error instanceof ApiError && error.status === 403) return null
        throw error
      }
    },
  })
}

function loadPage<T>(collection: keyof Collections, page: number, size = 30) {
  return http.get<Page<T>>(`${prefix}/${collection}?page=${page}&page_size=${size}`)
}

export function useResellerPage<K extends keyof Collections>(collection: K, page: number) {
  const key = useResellerKey()
  return useQuery({
    queryKey: [...key, collection, page],
    retry: false,
    queryFn: () => loadPage<Collections[K]>(collection, page),
  })
}

export function useResellerSalesChoices() {
  const key = useResellerKey()
  return useQuery({
    queryKey: [...key, "members", "choices"],
    retry: false,
    queryFn: async () => {
      const head = await loadPage<ResellerSale>("members", 1, 100)
      const items = [...head.items]
      for (let page = 2; page <= Math.ceil(head.total / head.page_size); page++) {
        items.push(...(await loadPage<ResellerSale>("members", page, 100)).items)
      }
      return items
    },
  })
}

export function useResellerSalesInvitations() {
  const key = useResellerKey()
  return useQuery({
    queryKey: [...key, "sales-invitations"],
    retry: false,
    queryFn: () => http.get<{ items: ResellerSalesInvitation[] }>(`${prefix}/invitations`),
  })
}

interface Command {
  path: string
  method?: "post" | "patch"
  body: Record<string, unknown>
}

export function useResellerCommand<T = unknown>() {
  const key = useResellerKey()
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ path, method = "post", body }: Command) => http[method]<T>(`${prefix}/${path}`, body),
    onSuccess: () => client.invalidateQueries({ queryKey: key }),
  })
}

export async function downloadResellerStatement(month: string) {
  const result = await requestBlob(`${prefix}/statements/${encodeURIComponent(month)}/export`)
  saveResellerCsv(result, `reseller-statement-${month}.csv`)
}

export function saveResellerCsv(
  { blob, filename }: { blob: Blob; filename: string | null },
  fallback: string,
) {
  const href = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = href
  link.download = filename ?? fallback
  link.click()
  setTimeout(() => URL.revokeObjectURL(href), 1000)
}
