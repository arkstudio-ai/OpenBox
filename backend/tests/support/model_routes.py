"""Declare a model's channel the way a deployment's ``models[].channel`` does.

The channel is never read from the model id (agent/model/profile.py), so a
test that sends a GPT-5 request through the Responses API states that route.
"""


def route_to_responses(monkeypatch, *model_ids: str) -> None:
    """Send ``model_ids`` (every model when none is named) through the Responses API."""
    from agent.model import profile

    declared = profile.declared_fields

    def fields(model_id: str) -> dict:
        found = declared(model_id)
        if not model_ids or model_id in model_ids:
            found = {**found, "channel": "responses"}
        return found

    monkeypatch.setattr(profile, "declared_fields", fields)
