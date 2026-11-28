"""The memory confirmation cards' continuations (agent.extensions.ContinuationHandler).

``question/continuation.py`` applied both kinds itself until the kernel got a
continuation registry; the code below is the same, moved. Both run inside the
transaction that locked the Session and write only through its ``db``.
``memory/plugin.py`` registers them: the forget card with ``MemoryCleanup``
(a forget the user confirmed is a deletion, which keeps working without the
feature plugin), the proposal card with ``MemoryPlugin``.
"""
from __future__ import annotations


class MemoryProposalContinuation:
    """The user confirmed, edited or declined a proposed memory."""

    kind = "memory_proposal"

    async def apply_locked(self, db, session, row, answer):
        metadata, answers = answer.metadata, answer.answers
        if row.status == "rejected":
            return {"title": "Memory proposal parked",
                "output": "The user dismissed the confirmation. The proposal stays pending, not approved. Do not re-propose it in this conversation.",
                "metadata": {**metadata, "rejected": True, "memory_id": row.continuation["memory_id"], "decision": "dismissed"}}, []
        from memory import service as memories
        from memory.policy import resolve_access_scope
        await memories.lock_memory_authority(db, user_id=row.user_id)
        access = await resolve_access_scope(db, user_id=row.user_id,
            workspace_id=row.continuation["workspace_id"], include_all_projects=True)
        memory = await memories._row_for_command(db, access, row.continuation["memory_id"])
        if memory is None or memory.status != "CANDIDATE" or not memories._live(memory):
            raise ValueError("The memory proposal is no longer available; ask for fresh confirmation")
        detail = row.questions[0].get("detail") or {}
        if "summary" in detail and (memory.value or {}).get("summary") != detail["summary"]:
            raise ValueError("The memory proposal changed after this question was asked; request fresh confirmation")
        choice = answers[0][0]
        expected = row.continuation.get("expected_revision", memory.revision)
        request_id = f"confirmation-card:{row.id}"
        if choice == "不用记":
            if not await memories.reject_note_in_session(db, access=access, proposal_id=memory.id,
                expected_revision=expected, request_id=request_id):
                raise ValueError("The memory proposal is no longer available")
            title, output = "Memory rejected", "The user declined. Do not save or re-propose this memory."
            metadata.update(memory_id=memory.id, decision="rejected")
        else:
            memory = await memories.confirm_note_in_session(db, access=access, proposal_id=memory.id,
                edited_summary=choice if choice != "记住" else None,
                expected_revision=expected, request_id=request_id)
            if memory is None:
                raise ValueError("The memory proposal is no longer available")
            title, output = "Memory saved", f"Saved the confirmed memory: {(memory.value or {}).get('summary', '')}"
            metadata.update(memory=memories._slim(memory), decision="confirmed" if choice == "记住" else "confirmed_edited")
        return {"title": title, "output": output, "metadata": metadata}, []


class MemoryForgetContinuation:
    """The user confirmed or declined forgetting one memory."""

    kind = "memory_forget"

    async def apply_locked(self, db, session, row, answer):
        metadata, answers = answer.metadata, answer.answers
        if row.status == "rejected":
            return {"title": "Memory kept", "output": "The user dismissed the question. Nothing was forgotten; do not say it was.",
                "metadata": {**metadata, "rejected": True, "memory_id": row.continuation["memory_id"], "decision": "dismissed"}}, []
        from memory import service as memories
        from memory.policy import resolve_access_scope
        memory_id = row.continuation["memory_id"]
        if answers[0][:1] != ["忘记"]:
            return {"title": "Memory kept", "output": "The user chose to keep this memory. Nothing was forgotten.",
                    "metadata": {**metadata, "memory_id": memory_id, "decision": "kept"}}, []
        await memories.lock_memory_authority(db, user_id=row.user_id)
        access = await resolve_access_scope(db, user_id=row.user_id,
            workspace_id=row.continuation["workspace_id"], include_all_projects=True)
        memory = await memories._row_for_command(db, access, memory_id)
        if memory is None or memory.deleted_at or memory.status != "ACTIVE":
            return {"title": "Memory already gone", "output": "This memory was already forgotten.",
                    "metadata": {**metadata, "memory_id": memory_id, "decision": "already_gone"}}, []
        if memory.revision != row.continuation.get("expected_revision", memory.revision):
            return {"title": "Memory kept", "output": "This memory changed after the question was asked, so nothing was "
                    "forgotten. Ask again if the user still wants it gone.",
                    "metadata": {**metadata, "memory_id": memory_id, "decision": "changed"}}, []
        await memories._forget_in_session(db, access, memory, expected_revision=memory.revision,
                                          request_id=f"forget-card:{row.id}")
        return {"title": "Memory forgotten", "output": "Forgotten. You will no longer use this memory; the chat itself "
                "is unchanged. Tell the user it is forgotten.",
                "metadata": {**metadata, "memory_id": memory_id, "decision": "forgotten"}}, []
