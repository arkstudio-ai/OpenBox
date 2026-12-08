import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useAuthStore } from "@/shared/api/auth-store"
import { http, requestBlob } from "@/shared/api/http"

const root = "/api/admin/resellers"

export interface AdminReseller {
  id: string
  name: string
  status: "active" | "disabled" | "terminated"
  contract_starts_at: string
  contract_ends_at: string
  active_customers: number
}

export interface AdminCommission {
  order_id: string
  sales_member_id: string | null
  amount_fen: number
  status: "pending" | "available" | "settled" | "reversed"
  available_at: string
}

export interface AdminStatement {
  id: string
  month: string
  total_fen: number
  invoice_number: string | null
  paid_at: string | null
  payment_reference: string | null
  period_closed: boolean
}

export interface RefundQuote {
  order_id: string
  paid_fen: number
  refund_fen: number
  used_ratios: Record<"video" | "gpt" | "days", string>
  limiting_factor: "video" | "gpt" | "days"
  status: "quote" | "pending" | "refunded"
  request_id?: string
  reclaimed_video_credits?: string | null
}

interface Page<T> {
  items: T[]
  page: number
  page_size: number
  total: number
}

export const resellerAdminPath = (id: string) => `${root}/${encodeURIComponent(id)}`
export const refundAdminPath = (id: string) => `/api/admin/billing/orders/${encodeURIComponent(id)}`

function useOperatorKey() {
  const user = useAuthStore((state) => state.user?.id)
  return ["admin-resellers", user] as const
}

export function useAdminResellers(page: number, q: string) {
  const key = useOperatorKey()
  const search = new URLSearchParams({ page: String(page), q })
  return useQuery({
    queryKey: [...key, "list", page, q],
    retry: false,
    queryFn: () => http.get<Page<AdminReseller>>(`${root}?${search}`),
  })
}

export function useAdminResellerData<K extends "commissions" | "statements">(
  id: string,
  section: K,
  page: number,
) {
  const key = useOperatorKey()
  return useQuery({
    queryKey: [...key, id, section, page],
    enabled: Boolean(id),
    retry: false,
    queryFn: () =>
      http.get<Page<K extends "commissions" ? AdminCommission : AdminStatement>>(
        `${resellerAdminPath(id)}/${section}?page=${page}`,
      ),
  })
}

export function useAdminResellerCommand<T = unknown>() {
  const key = useOperatorKey()
  const client = useQueryClient()
  return useMutation({
    mutationFn: ({ path, body }: { path: string; body?: Record<string, unknown> }) =>
      http.post<T>(path, body),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: key })
    },
  })
}

export async function exportAdminStatement(id: string, month: string) {
  const download = await requestBlob(
    `${resellerAdminPath(id)}/statements/${encodeURIComponent(month)}/export`,
  )
  const url = URL.createObjectURL(download.blob)
  const anchor = document.createElement("a")
  anchor.href = url
  anchor.download = download.filename ?? `reseller-statement-${month}.csv`
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
