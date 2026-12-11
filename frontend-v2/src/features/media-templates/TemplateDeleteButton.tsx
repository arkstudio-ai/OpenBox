import { useState } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { cn } from "@/shared/lib/cn"
import { Dialog, DialogActions, DialogBody, DialogTitle } from "@/shared/ui/Dialog"
import { useMediaScope, type MediaStatus } from "./api"
import { button, useMediaText } from "./shared"

export function TemplateDeleteButton({
  path,
  title,
  status,
  disabled,
  onRemoved,
}: {
  path: string
  title: string
  status: MediaStatus
  disabled?: boolean
  onRemoved?: () => void
}) {
  const { tx: t } = useMediaText()
  const errorMessage = useApiErrorMessage()
  const scope = useMediaScope()
  const cache = useQueryClient()
  const [open, setOpen] = useState(false)
  const remove = useMutation({
    mutationFn: () => http.delete<void>(path),
    onSuccess: () => {
      setOpen(false)
      onRemoved?.()
      for (const key of ["workshop", "mine", "catalog", "admin"]) {
        void cache.invalidateQueries({ queryKey: [...scope, key], exact: key === "workshop" })
      }
    },
  })
  if (!["draft", "rejected", "withdrawn", "listed"].includes(status)) return null
  const listed = status === "listed"
  const close = () => {
    if (remove.isPending) return
    setOpen(false)
    remove.reset()
  }
  return (
    <>
      <button
        type="button"
        className={cn(button, "text-dangerink")}
        disabled={disabled}
        onClick={() => setOpen(true)}
      >
        {t("deleteTemplate")}
      </button>
      <Dialog open={open} onClose={close} label={t("deleteTemplate")}>
        <DialogTitle>{t("deleteTemplate")}</DialogTitle>
        <DialogBody>{t(listed ? "deleteTemplateDelist" : "deleteTemplateWarning", { title })}</DialogBody>
        {remove.error && (
          <p role="alert" className="text-dangerink text-sm">
            {errorMessage(remove.error)}
          </p>
        )}
        <DialogActions>
          <button type="button" className={button} onClick={close} disabled={remove.isPending} data-autofocus>
            {t(listed ? "close" : "cancel")}
          </button>
          {!listed && (
            <button
              type="button"
              className={cn(button, "bg-danger text-bg hover:bg-danger")}
              onClick={() => remove.mutate()}
              disabled={remove.isPending || disabled}
            >
              {t("deleteTemplateConfirm")}
            </button>
          )}
        </DialogActions>
      </Dialog>
    </>
  )
}
