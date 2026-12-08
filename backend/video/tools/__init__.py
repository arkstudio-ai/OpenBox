"""Video production tools and their model-facing cards."""

#: Result metadata a video tool's call keeps in history: the job and provider task to recover, its asset and status.
VIDEO_RESULT_METADATA = frozenset({
    "asset_id", "count", "guided_action_finished", "http_status", "job_id", "provider_task_id",
})
