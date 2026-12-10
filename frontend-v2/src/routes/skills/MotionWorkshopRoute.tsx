import { useNavigate, useParams } from "react-router"
import { completeAsset, createAsset, putToOss } from "@/features/chat"
import { MotionWorkshop } from "@/features/media-templates"
import { ApiError } from "@/shared/api/http"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { paths } from "@/shared/router/paths"

async function upload(sessionId: string, file: File, progress: (value: number) => void) {
  const workspace = useWorkspaceStore.getState().currentId
  const verifyScope = () => {
    if (workspace !== useWorkspaceStore.getState().currentId) {
      throw new ApiError(409, "MOTION_WORKSHOP_WORKSPACE_CHANGED", "")
    }
  }
  const ticket = await createAsset(file.name, file.type, file.size, sessionId)
  verifyScope()
  await putToOss(ticket, file, progress)
  verifyScope()
  return (await completeAsset(ticket.id)).id
}

export default function MotionWorkshopRoute() {
  const { draftId } = useParams<{ draftId: string }>()
  const navigate = useNavigate()
  return (
    <MotionWorkshop id={draftId} select={(id) => void navigate(paths.mediaWorkshop(id))} upload={upload} />
  )
}
