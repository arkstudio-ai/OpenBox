import { create } from "zustand"
import { combineDrafts, type RestoredDraft } from "../lib/returned-input"

/** Queued messages a Stop handed back, held per session until that
 *  conversation's composer takes them. The Stop request outlives the page
 *  that sent it: if the person opens another conversation before it answers,
 *  the words wait here instead of being lost. */
export const useReturnedDrafts = create<{
  drafts: ReadonlyMap<string, RestoredDraft>
  hold: (sessionId: string, draft: RestoredDraft) => void
  take: (sessionId: string) => void
}>((set) => ({
  drafts: new Map(),
  hold: (sessionId, draft) => set((state) => {
    const held = state.drafts.get(sessionId)
    return { drafts: new Map(state.drafts).set(sessionId, held ? combineDrafts(held, draft) : draft) }
  }),
  take: (sessionId) => set((state) => {
    if (!state.drafts.has(sessionId)) return state
    const drafts = new Map(state.drafts)
    drafts.delete(sessionId)
    return { drafts }
  }),
}))
