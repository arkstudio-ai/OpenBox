"""Computer performance evidence survives tool-part persistence filtering."""

from agent.processor import persisted_tool_metadata
from tool.builtin.computer import computer_tool


def test_computer_timings_batch_and_lease_are_persisted():
    observed = persisted_tool_metadata({
        "timings": {"execute_ms": 150, "oss_ms": 1200, "total_ms": 2200},
        "batch_size": 3,
        "lease": {"wait_ms": 42, "ttl_seconds": 180},
        "geometry": {"native": [3840, 2160]},
        "private_internal": "drop-me",
    }, computer_tool)

    assert observed == {
        "timings": {"execute_ms": 150, "oss_ms": 1200, "total_ms": 2200},
        "batch_size": 3,
        "lease": {"wait_ms": 42, "ttl_seconds": 180},
    }


def test_schema_rejections_reach_the_behavior_metrics():
    from tests.manual.agent_behavior_eval import extract_metrics
    metadata = persisted_tool_metadata({"error_code": "invalid_arguments", "validation_input": "private"})
    metrics = extract_metrics([], [{"tool": "skill", "status": "error", "metadata": metadata}], {"skill"})
    assert metrics.malformed_detail == [{"tool": "skill", "kind": "schema_rejected"}]
    assert "validation_input" not in metadata
