import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { getRecordingScope, transcribeRecording, type RecordingDraft } from "./recorded-voice"

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
})
let calls: Array<{ path: string; method: string; workspace: string | null }>
let putStatus: number

beforeEach(() => {
  useAuthStore.getState().setAuth("test-token", { id: "u1", username: "u1", role: "user" })
  useWorkspaceStore.getState().setCurrent("workspace")
  calls = []
  putStatus = 200
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const { host, pathname: path } = new URL(url, "http://local.test")
    const method = init?.method ?? "GET"
    calls.push({ path, method, workspace: new Headers(init?.headers).get("X-Workspace-Id") })
    if (host === "object.invalid") return new Response(null, { status: putStatus })
    if (path === "/api/assets") return json({ id: "voice-asset", putUrl: "https://object.invalid/upload", headers: {} })
    if (path === "/api/assets/voice-asset/complete") return json({ id: "voice-asset" })
    if (path === "/api/assets/voice-asset/transcribe") return json({ text: "hello", duration_ms: 1200 })
    if (path === "/api/assets/voice-asset" && method === "DELETE") return json({ ok: true })
    throw new Error(`Unexpected test request: ${method} ${path}`)
  }))
})

afterEach(() => {
  useAuthStore.getState().clearAuth()
  useWorkspaceStore.getState().clear()
  vi.unstubAllGlobals()
})

const draft = (): RecordingDraft => ({ client_id: "c1", blob: new Blob(["wav"]), duration_ms: 1200 })

it("gives back the ticket of a recording whose upload failed, in the recording's workspace", async () => {
  putStatus = 500
  const recording = draft()
  await expect(transcribeRecording(recording, getRecordingScope(), () => {})).rejects.toThrow("Recording upload failed")
  await vi.waitFor(() => expect(calls.filter(({ method }) => method === "DELETE"))
    .toEqual([{ path: "/api/assets/voice-asset", method: "DELETE", workspace: "workspace" }]))
  expect(recording.asset_id).toBeUndefined()
})

it("keeps the ticket of a recording that landed", async () => {
  const recording = draft()
  expect(await transcribeRecording(recording, getRecordingScope(), () => {})).toMatchObject({
    asset_id: "voice-asset", text: "hello" })
  expect(calls.some(({ method }) => method === "DELETE")).toBe(false)
})
