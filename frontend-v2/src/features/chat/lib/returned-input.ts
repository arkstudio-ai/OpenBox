// Stop cancels the messages still queued behind a run and hands them back,
// so nothing sent before Stop runs after it (docs/plans/stop-returns-queued-input.md).
// The person decides what to do with them in the composer.
import type { AttachableResource } from "./resource-ref"

/** A queued message no run had claimed yet, as the abort receipt returns it. */
export interface ReturnedInput {
  id: string
  clientMessageId: string | null
  /** Without the `@skill:` prefix the composer adds on send. */
  text: string
  selectedSkills: string[]
  /** Resource-centre entries; deleted files are already left out. */
  attachments: AttachableResource[]
}

export interface RestoredDraft {
  text: string
  selectedSkills: string[]
  attachments: AttachableResource[]
}

/** One draft from every returned message, in the order they were sent. */
export function mergeReturnedInputs(inputs: ReturnedInput[] | undefined): RestoredDraft | null {
  if (!inputs?.length) return null
  return inputs
    .map(({ text, selectedSkills, attachments }): RestoredDraft => ({ text: text.trim(), selectedSkills, attachments }))
    .reduce(combineDrafts)
}

/** `first` then `second`: texts on their own lines, Skills and files once each. */
export function combineDrafts(first: RestoredDraft, second: RestoredDraft): RestoredDraft {
  const attachments = new Map(first.attachments.map((file) => [file.id, file]))
  for (const file of second.attachments) if (!attachments.has(file.id)) attachments.set(file.id, file)
  return {
    text: [first.text, second.text].filter(Boolean).join("\n"),
    selectedSkills: [...new Set([...first.selectedSkills, ...second.selectedSkills])],
    attachments: [...attachments.values()],
  }
}
