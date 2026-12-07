import { useEffect, useState, type Dispatch, type SetStateAction } from "react"
import type { ComposerDraft } from "../components/Composer"
import type { RestoredDraft } from "../lib/returned-input"
import { useReturnedDrafts } from "../stores/returned-drafts"

/** Puts what a Stop handed back for this conversation into its composer
 *  draft, once: taking it from the store keeps a reopened conversation from
 *  putting it back again. */
export function useHandedBackDraft(sessionId: string, setDraft: Dispatch<SetStateAction<ComposerDraft | undefined>>) {
  const handedBack = useReturnedDrafts((state) => state.drafts.get(sessionId))
  const [placed, setPlaced] = useState<RestoredDraft>()
  if (handedBack && handedBack !== placed) {
    setPlaced(handedBack)
    setDraft((previous) => ({ text: handedBack.text, nonce: (previous?.nonce ?? 0) + 1, restored: handedBack }))
  }
  useEffect(() => {
    if (handedBack) useReturnedDrafts.getState().take(sessionId)
  }, [handedBack, sessionId])
}
