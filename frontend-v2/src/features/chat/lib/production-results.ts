import type { ToolPart } from "@/shared/types/api"
import type { ArtifactGroup } from "./content-view"
import { isFinalVideoArtifact, isSharedVideoCopy } from "./video-delivery"

export interface VideoProductionResult {
  id: string
  title: string | null
  status: "working" | "failed" | "materials" | "delivered"
  finals: ArtifactGroup[]
  materials: ArtifactGroup[]
  order: number
}

function value(input: unknown): string | null {
  return typeof input === "string" && input.trim() ? input.trim() : null
}

function toolField(tool: ToolPart | null, key: string): string | null {
  const output = tool?.output?.split("\n").find((line) => line.startsWith(`${key}=`))
  return value(tool?.metadata?.[key]) ?? value(tool?.input?.[key]) ?? value(output?.slice(key.length + 1))
}

function productionKey(group: ArtifactGroup): string | null {
  const segmentOwner = /^video:([^:]+):segment:[^:]+$/.exec(group.id)?.[1]
  const id = value(group.metadata.production_id)
    ?? (segmentOwner === "unknown" ? null : segmentOwner)
  return id ? `production:${id}` : null
}

function standaloneJob(group: ArtifactGroup): string | null {
  const job = value(group.metadata.job_id)
  return job && group.id === `video:${job}:final` && !value(group.metadata.segment_id) ? job : null
}

type PositionedTool = { tool: ToolPart; order: number }
type ResultEntry = (id: string, order: number) => VideoProductionResult

function applyToolStates(tools: PositionedTool[], standaloneJobs: Set<string>, entry: ResultEntry) {
  const running = new Set(["queued", "in_progress", "submitting", "dispatching", "rendering"])
  for (const { tool, order } of tools) {
    if (tool.tool !== "video_generate" && tool.tool !== "video_render") continue
    const production = toolField(tool, "production_id")
    const job = toolField(tool, "job_id")
    const status = toolField(tool, "status")
    const id = production ? `production:${production}` :
      job && (standaloneJobs.has(job) ? `job:${job}` : "legacy-materials")
    if (!id) continue
    const result = entry(id, order)
    result.title ??= toolField(tool, "production_title") ?? value(tool.input?.title)
    if (production && (tool.status === "error" || status === "failed" || status === "transfer_failed")) {
      result.status = "failed"
    } else if (tool.status === "running" || tool.status === "pending" ||
      tool.metadata?.still_running === true || running.has(status ?? "")) {
      result.status = "working"
    } else if (status === "completed" || status === "cancelled") {
      result.status = "materials"
    }
  }
}

function assetOwners(groups: ArtifactGroup[]) {
  const index = new Map<string, Set<ArtifactGroup>>()
  for (const group of groups) {
    for (const { asset_id } of group.parts) {
      if (!asset_id) continue
      const owners = index.get(asset_id) ?? new Set()
      owners.add(group)
      index.set(asset_id, owners)
    }
  }
  return index
}

function originalVideos(group: ArtifactGroup, originals: ArtifactGroup[], byAsset: ReturnType<typeof assetOwners>) {
  const shared = group.sourceTool?.tool === "share_file" && group.parts.some((part) => part.mime_type?.startsWith("video/"))
  if (group.artifactKind === "video_segment" || (!shared && !isFinalVideoArtifact(group))) return
  const owners = new Set(group.parts.flatMap((part) => [...(byAsset.get(part.asset_id ?? "") ?? [])]))
  if (owners.size === 0 && shared) {
    for (const original of originals) {
      if (isSharedVideoCopy(group, original)) owners.add(original)
    }
  }
  return owners
}

function standaloneVideos(ownersByGroup: Map<ArtifactGroup, Set<ArtifactGroup>>) {
  const keys = new Map<ArtifactGroup, string>()
  const jobs = new Set<string>()
  for (const [group, owners] of ownersByGroup) {
    if (owners.size !== 1 || productionKey(group)) continue
    const [source] = owners
    if (productionKey(source)) continue
    const job = standaloneJob(source)
    // Keep undelivered shots in the materials card. A proven share can
    // reserve a standalone card while a historical turn is still streaming.
    if (!isFinalVideoArtifact(group) && !(job && isSharedVideoCopy(group, source))) continue
    keys.set(source, job ? `job:${job}` : `standalone:${source.id}`)
    if (job) jobs.add(job)
  }
  return { keys, jobs }
}

function markDelivered(result: VideoProductionResult) {
  if (!result.finals.length) return
  result.finals.sort((a, b) => a.order - b.order)
  result.status = "delivered"
  const deliveredAssets = new Set<string>()
  result.finals = result.finals.flatMap((group) => {
    const parts = group.parts.filter((part) => {
      if (!part.asset_id) return true
      const duplicate = deliveredAssets.has(part.asset_id)
      deliveredAssets.add(part.asset_id)
      return !duplicate
    })
    return parts.length ? [{ ...group, parts }] : []
  })
  result.materials = result.materials.flatMap((group) => {
    if (result.finals.some((final) => isSharedVideoCopy(final, group))) return []
    const parts = group.parts.filter((part) => !part.asset_id || !deliveredAssets.has(part.asset_id))
    return parts.length ? [{ ...group, parts }] : []
  })
}

export function buildProductionResults(
  groups: ArtifactGroup[],
  tools: PositionedTool[],
  streaming: boolean,
): { productions: VideoProductionResult[]; other: ArtifactGroup[] } {
  const byId = new Map<string, VideoProductionResult>()
  function entry(id: string, order: number) {
    let result = byId.get(id)
    if (!result) {
      result = { id, title: null, status: streaming ? "working" : "materials", finals: [], materials: [], order }
      byId.set(id, result)
    } else {
      result.order = Math.min(result.order, order)
    }
    return result
  }

  const originals = groups.filter((g) => g.artifactKind === "video_segment" || (isFinalVideoArtifact(g) && productionKey(g)))
  const byAsset = assetOwners(originals)
  const ownersByGroup = new Map<ArtifactGroup, Set<ArtifactGroup>>()
  for (const group of groups) {
    const owners = originalVideos(group, originals, byAsset)
    if (owners?.size) ownersByGroup.set(group, owners)
  }
  const standalone = standaloneVideos(ownersByGroup)
  const sourceKey = (source: ArtifactGroup) =>
    productionKey(source) ?? standalone.keys.get(source) ?? "legacy-materials"
  applyToolStates(tools, standalone.jobs, entry)
  const productionKeys = new Set([...byId.keys(), ...originals.map(productionKey)])
  const other: ArtifactGroup[] = []
  for (const group of groups) {
    const finalVideo = isFinalVideoArtifact(group)
    const segment = group.artifactKind === "video_segment"
    const known = productionKey(group)
    const ownerKeys = new Set(
      [...(ownersByGroup.get(group) ?? [])].map(sourceKey).filter((key) => !finalVideo || key !== "legacy-materials"),
    )
    const [ownerKey] = ownerKeys
    const asset = group.parts.length === 1 && group.parts[0].asset_id
    const key = known && (segment || finalVideo || productionKeys.has(known))
      ? known
      : ownerKeys.size === 1 ? ownerKey
      : segment ? sourceKey(group)
      : finalVideo ? (asset ? `video-asset:${asset}` : `file:${group.id}`)
      : null
    if (!key) {
      other.push(group)
      continue
    }
    const result = entry(key, group.order)
    if (known || finalVideo) result.title ??= group.label
    if (finalVideo) result.finals.push(group)
    else result.materials.push(group)
  }
  const productions = [...byId.values()].sort((a, b) => a.order - b.order)
  productions.forEach(markDelivered)
  return { productions, other }
}
