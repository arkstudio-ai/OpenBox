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
  const attachments = new Map<string, AttachableResource>()
  for (const input of inputs) for (const file of input.attachments) if (!attachments.has(file.id)) attachments.set(file.id, file)
  return {
    text: inputs.map((input) => input.text.trim()).filter(Boolean).join("\n"),
    selectedSkills: [...new Set(inputs.flatMap((input) => input.selectedSkills))],
    attachments: [...attachments.values()],
  }
}
