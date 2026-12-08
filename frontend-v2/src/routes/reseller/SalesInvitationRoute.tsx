import { useMutation, useQuery } from "@tanstack/react-query"
import { useTranslation } from "react-i18next"
import { Link, useParams } from "react-router"
import { http } from "@/shared/api/http"
import { paths } from "@/shared/router/paths"
import { Spinner } from "@/shared/ui/Spinner"

export default function SalesInvitationRoute() {
  const { t } = useTranslation("reseller")
  const { token = "" } = useParams()
  const endpoint = `/api/reseller-invitations/${encodeURIComponent(token)}`
  const invitation = useQuery({
    queryKey: ["reseller-invitation", token],
    queryFn: () => http.get<{ reseller_name: string; accepted: boolean }>(endpoint),
    retry: false,
  })
  const accept = useMutation({
    mutationFn: () => http.post<{ status: "accepted" }>(`${endpoint}/accept`),
  })
  const accepted = accept.isSuccess || invitation.data?.accepted

  return (
    <main className="flex min-h-screen items-center justify-center bg-bg p-6 text-ink">
      <section className="flex w-full max-w-md flex-col items-center gap-4 rounded-3xl border border-hair bg-panel p-7">
        <h1 className="text-xl font-medium">{t("salesInvitationTitle")}</h1>
        {invitation.isPending && <Spinner className="size-5" />}
        {(invitation.isError || accept.isError) && (
          <p role="alert">{t("errors.RESELLER_INVITATION_UNAVAILABLE")}</p>
        )}
        {accepted ? (
          <Link to={paths.reseller()} className="rounded-full bg-ink px-5 py-2.5 text-sm text-bg">
            {t("openResellerPortal")}
          </Link>
        ) : invitation.data && (
          <>
            <p className="text-center text-sm">{t("salesInvitationDetails", { name: invitation.data.reseller_name })}</p>
            <button type="button" onClick={() => accept.mutate()} disabled={accept.isPending}
              className="rounded-full bg-ink px-5 py-2.5 text-sm text-bg disabled:opacity-50">
              {t("acceptSalesInvitation")}
            </button>
          </>
        )}
      </section>
    </main>
  )
}
