---
name: fixed-template-video
description: Execute an approved creator video template after OpenBox confirms its cut slots.
---

# Fixed template video

Use the confirmed cut plan for this render. Each listed slot represents one cut in the finished video. Follow the recorded dependencies in `production_order`. Bind today's reference assets in the listed order and reuse them wherever the same source step occurs. Preserve the plot, speaking roles and approved lines. Prepare missing intermediate images before submitting independent slots in parallel. Use the current user's approved materials and directions throughout.

- Call `video_generate` with `action=submit`, the issued `template_slot`, a creative prompt and the slot's input assets. Omit `shot`, `idempotency_key`, `model` and `resolution`. The server binds the number, task key and recorded input roles. Supply one generated take per required slot. An unchanged source cut requires no generation.
- Call `video_generate(action="await_ready")` without IDs. Use the receipts to recover already submitted work, including after an interruption. Request `template_retry=true` only for a confirmed technical failure or to fix a cut rejected after review in Perfect Film mode.
- The server exposes `video_compose` once every required cut has a completed take. Use `template_stage="final"` for delivery or `master` for a clean master. The server selects assets and restores the original cut boundaries. Supply captions, texts or intentional source trims as needed. To trim inside a take, its asset ID and `in_sec` may be given in `timeline.shots`. Omit the list when no source trims are needed. Call `await_ready` with the same stage and omit the job ID.
- Submit unscored takes with their original speech and ambience. Let the App apply the selected soundtrack; if a suitable prepared track is available, pass it as `music.track_id`. When live music search fails, proceed with the App's automatic fallback.

The generic filming guide only applies to choices left open by the cut plan. Choose a supported generation aspect ratio with the same orientation as the template. Composition restores the exact template canvas. Keep references in their recorded roles, distinguish final cut length from source generation length, and preserve enough source audio for the approved dialogue.
