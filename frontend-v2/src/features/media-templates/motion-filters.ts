export const MOTION_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"] as const
export const HANDHELD_SHAPES = ["none", "compact", "long", "wide", "other"] as const
export const IMAGE_REQUIREMENTS = ["required", "optional"] as const

export type HandheldShape = (typeof HANDHELD_SHAPES)[number]

export interface MotionCriteria {
  aspect_ratio?: string
  duration_sec?: string
  has_dialogue?: string
  hero_image?: string
  product_image?: string
  handheld_shape?: string
  tags?: string[]
}

export function addMotionCriteria(params: URLSearchParams, { tags, ...filters }: MotionCriteria) {
  params.set("mode", "motion")
  for (const [name, value] of Object.entries(filters)) {
    if (value) params.set(name, value)
  }
  for (const tag of tags ?? []) params.append("tags", tag)
}
