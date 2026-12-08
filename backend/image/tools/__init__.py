"""Image generation and delivery tools."""

#: Result metadata an image tool's call keeps in history: the provider operation to recover and the images received.
IMAGE_RESULT_METADATA = frozenset({
    "asset_id", "asset_ids", "count", "http_status", "manual_review", "missing_count", "operation_key",
    "provider_task_id", "received_count", "requested_count",
})
