"""Agent tools for guided Light production."""

#: Result metadata a Light tool's call keeps in history: its job, its assets and whether its guided step finished.
LIGHT_RESULT_METADATA = frozenset({"asset_id", "asset_ids", "count", "guided_action_finished", "job_id"})
