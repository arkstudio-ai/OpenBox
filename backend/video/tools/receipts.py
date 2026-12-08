"""Model-readable receipts shared by video generation and composition."""

def reuse_origin_lines(job) -> list[str]:
    """Keep legacy content-cache receipts honest without exposing their source owner."""
    result = getattr(job, "result_data", None)
    if not isinstance(result, dict) or result.get("reuse") is not True:
        return []
    return [
        "generation_origin=reused_existing",
        "new_generation=false",
        "generation_instruction=This job copied an existing video; no new provider generation "
        "was performed. Do not describe it as regenerated. A requested fresh take needs a new submit key.",
    ]


def job_lines(
    job,
    asset=None,
    *,
    queue_position: int | None = None,
    retry_after: int | None = 5,
    attached: bool | None = None,
    credits: str | None = None,
) -> list[str]:
    """The job's receipt. ``credits`` is the charge as this session reads it (``tool_job_lines``)."""
    lines = [f"job_id={job.id}", f"status={job.status}", *reuse_origin_lines(job)]
    roles = (getattr(job, "request_data", None) or {}).get("roles")
    if getattr(job, "kind", None) == "segment" and isinstance(roles, list):
        # The roles the provider received for the shot's references, so a
        # review can tell which reference the clip was asked to follow.
        roles = [role for role in roles if isinstance(role, str)]
        lines.append(f"reference_roles={','.join(roles) if roles else 'none'}")
    if (getattr(job, "request_data", None) or {}).get("background_review"):
        lines.append("background_review=true; await_ready returns the picture, speech and timings.")
    production_id = getattr(job, "production_id", None)
    segment_id = getattr(job, "segment_id", None)
    if production_id:
        lines.append(f"production_id={production_id}")
    if segment_id:
        lines.append(f"segment_id={segment_id}")
    character_reference = (job.request_data or {}).get("character_reference_asset_id")
    if character_reference:
        lines.append(f"character_reference_asset_id={character_reference}")
    if (job.request_data or {}).get("comfy_worker"):
        lines.append(f"comfy_worker={job.request_data['comfy_worker']}")
    if job.provider_task_id:
        lines.append(f"provider_task_id={job.provider_task_id}")
    if job.sandbox_job_id:
        lines.append(f"sandbox_job_id={job.sandbox_job_id}")
    if queue_position is not None:
        lines.append(f"queue_position={queue_position}")
    if retry_after is not None and job.status not in {"completed", "failed", "cancelled"}:
        lines.append(f"retry_after_seconds={retry_after}")
    if asset and asset.status == "ready":
        lines.extend(
            [
                f"asset_id={asset.id}",
                f"name={asset.name}",
                f"bytes={asset.size}",
                (
                    "workspace_instruction=for bash/share_file use only workspace_path; "
                    "if absent, call video_generate action=fetch with this asset_id "
                    "to obtain the actual workspace path"
                ),
            ]
        )
        from video.jobs import DIRECT_CLAIM
        shown = attached if attached is not None else getattr(job, "attached_message_id", None) not in (None, "", DIRECT_CLAIM)
        lines.append(f"shown_in_chat={'true' if shown else 'false'}")
        if (job.request_data or {}).get("final_clip"):
            lines.append("delivery=final_card_shown" if shown else "delivery=final_card_pending")
        handoff = ("Use the playable card already in chat. Reattach only if the person asks." if shown
                   else "Use action=attach with this asset_id to show the ready video when delivering.")
        lines.append(f"delivery_instruction={handoff} Deliver through the card and its download button; never write a markdown URL.")
        if getattr(job, "kind", None) == "render":
            lines.append(
                "handoff_instruction=use the attached final-video card or "
                "action=attach; never construct a markdown URL from path or asset_id"
            )
    if credits is not None and job.status == "completed":
        from billing.media import billing_status_lines

        lines.append(f"credits={credits}")
        lines += billing_status_lines()
    if job.error:
        lines.append(f"error={job.error}")
    if getattr(job, "kind", None) == "segment" and job.status == "completed" and production_id and segment_id:
        lines.extend(
            [
                f"transcription_idempotency_key={production_id}:{segment_id}:stt",
                "next_action=video_transcribe.submit",
                (
                    "instruction=generation is terminal; do not call video_generate again; "
                    "submit video_transcribe for this segment, then wait on the returned "
                    "transcription job_id"
                ),
            ]
        )
    return lines


async def tool_job_lines(job, ctx, asset=None, *, retry_after: int | None = 5, attached: bool | None = None) -> list[str]:
    """``job_lines`` with the recorded charge in the credits this session is billed in."""
    from billing.denomination import ONE, present_tool_credits, snapshot_ratio

    result = getattr(job, "result_data", None) or {}
    if job.status != "completed" or result.get("credits") is None:
        return job_lines(job, asset, retry_after=retry_after, attached=attached)
    prefix = "compose" if getattr(job, "kind", None) == "compose" else "generate"
    quote = (job.request_data or {}).get("billing_quote") or {}
    credits = await present_tool_credits(
        result["credits"], ctx.session_id, usage_key=f"{prefix}:{job.id}",
        recorded_ratio=snapshot_ratio(quote.get("snapshot")) if quote else ONE,
    )
    return job_lines(job, asset, retry_after=retry_after, attached=attached, credits=credits)
