"""Event type constants matching frontend types/sse.ts."""

# Session events
SESSION_STATUS = "session.status"
SESSION_FINALIZING = "session.finalizing"
SESSION_TITLE = "session.title"
SESSION_ERROR = "session.error"
SESSION_DIFF = "session.diff"
SESSION_COMPACTION_START = "session.compaction.start"
SESSION_COMPACTION_COMPLETE = "session.compaction.complete"
SESSION_UPDATED = "session.updated"

# Message events
MESSAGE_CREATED = "message.created"
MESSAGE_UPDATED = "message.updated"
MESSAGE_TEXT_DELTA = "message.text_delta"

# Post-commit invalidation hints, without message text or private asset URLs.
# AGENT_INBOX_UPDATED from a cancellation also lists `canceled` [{id, clientMessageId}],
# so the client that sent those inputs drops their queued echoes.
AGENT_INBOX_UPDATED = "agent.inbox.updated"
ASSET_UPDATED = "asset.updated"

# Part events
PART_CREATED = "part.created"
PART_UPDATED = "part.updated"
PART_DELTA = "part.delta"

# Tool events
TOOL_RUNNING = "tool.running"
TOOL_COMPLETED = "tool.completed"
TOOL_ERROR = "tool.error"

# Interaction events
# Internal: an "always" approval stored its rules; every worker merges them into its cache.
PERMISSION_GRANTED = "permission.granted"
QUESTION_ASKED = "question.asked"
QUESTION_REPLIED = "question.replied"
QUESTION_REJECTED = "question.rejected"
TODO_UPDATED = "todo.updated"

# Toast notifications (F10)
TOAST = "toast"

# Message centre: unread counts changed for `userId`; clients refetch.
INBOX_UPDATED = "inbox.updated"

# A task's desired/observed state changed (assistant/control.py publish_task_control): a call in progress
# tells the user (voice/control_notes.py). Payload: userId, workspaceId, sessionId (the main session),
# executionSessionId, taskId, desiredState, observedState, controlRevision, reason.
ASSISTANT_TASK_CONTROL = "assistant.task.control"

# The assistant profile of `userId` changed (Settings, or the assistant in chat: assistant/profile.py);
# every open client and a call in progress use `profile` at once (name "" is the default name).
ASSISTANT_PROFILE_UPDATED = "assistant.profile.updated"

# Cron events
CRON_JOB_CREATED = "cron.job.created"
CRON_JOB_UPDATED = "cron.job.updated"
CRON_JOB_STARTED = "cron.job.started"
CRON_JOB_COMPLETED = "cron.job.completed"
CRON_JOB_FAILED = "cron.job.failed"
CRON_JOB_INJECTED = "cron.job.injected"
CRON_JOB_AUTO_DISABLED = "cron.job.auto_disabled"

# Dev-browser events
DEVBROWSER_STATUS = "devbrowser.status"

# Server internal events
SERVER_CONNECTED = "server.connected"
SERVER_HEARTBEAT = "server.heartbeat"
