"""Tests for the single-cycle cloud runner and MCP transport."""

from __future__ import annotations

import json

import pytest

from runtime.causal_engine import CausalEngine
from runtime.evolve_once import run_evolution
from runtime.heartbeat_agent import HeartbeatAgent
from runtime.memory_manager import MemoryManager


class FakeResponse:
    def __init__(self, body: str, headers: dict[str, str] | None = None) -> None:
        self.body = body.encode()
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return self.body


def test_mcp_client_initializes_streamable_http_and_calls_tool(tmp_path, monkeypatch):
    memory = MemoryManager(tmp_path / "memory.sqlite3", tmp_path / "strategies.json")
    graph = CausalEngine(tmp_path / "memory.sqlite3")
    agent = HeartbeatAgent(memory, graph, "http://127.0.0.1:8000/mcp")
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((json.loads(request.data), request.headers, timeout))
        if request.data and json.loads(request.data).get("method") == "initialize":
            return FakeResponse(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "result": {"protocolVersion": "2025-03-26"},
                    }
                ),
                {"Mcp-Session-Id": "test-session"},
            )
        if json.loads(request.data).get("method") == "tools/call":
            return FakeResponse(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "state": "SUPERPOSITION_HELD",
                                            "trace": [],
                                        }
                                    ),
                                }
                            ]
                        },
                    }
                )
            )
        return FakeResponse("")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    result = agent._call_mcp("How does feedback work?")

    assert result["state"] == "SUPERPOSITION_HELD"
    assert requests[0][0]["method"] == "initialize"
    assert requests[1][0]["method"] == "notifications/initialized"
    call_body, call_headers, _ = requests[2]
    assert call_body["params"]["name"] == "investigate_and_learn"
    assert call_body["params"]["arguments"]["query"] == "How does feedback work?"
    assert call_headers["Mcp-session-id"] == "test-session"
    assert call_headers["Mcp-protocol-version"] == "2025-03-26"
    memory.close()
    graph.close()


def test_mcp_tool_error_is_reported_for_standalone_fallback():
    with pytest.raises(RuntimeError, match="MCP tool returned an error: tool unavailable"):
        HeartbeatAgent._parse_mcp_result(
            {
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "tool unavailable"}],
                }
            }
        )


def test_dry_run_uses_injected_topic_without_persisting_state(tmp_path):
    telemetry = run_evolution(
        root=tmp_path,
        dry_run=True,
        inject_topic="Explore cloud feedback",
        mcp_endpoint="http://127.0.0.1:1/mcp",
    )

    assert telemetry["cycle_count"] == 1
    assert telemetry["last_cycle"]["topic"] == "Explore cloud feedback"
    assert telemetry["mcp_connected"] is False
    assert len(telemetry["recent_cycles"]) == 1
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "web" / "live_state.json").exists()


def test_cloud_history_keeps_only_last_50_cycles(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    history = {
        "cycle_count": 70,
        "cycles": [
            {
                "cycle_number": number,
                "topic": f"topic {number}",
                "model": {
                    "cause": f"cause {number}",
                    "mechanism": f"mechanism {number}",
                    "effect": f"effect {number}",
                    "confidence": 0.5,
                    "source": "test",
                },
                "reasoning_trace": [],
                "accuracy": 0.5,
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
            for number in range(21, 71)
        ],
        "curiosity_queue": [],
    }
    (data / "evolution_history.json").write_text(json.dumps(history))

    telemetry = run_evolution(
        root=tmp_path,
        mcp_endpoint="http://127.0.0.1:1/mcp",
    )
    saved = json.loads((data / "evolution_history.json").read_text())

    assert telemetry["cycle_count"] == 71
    assert len(saved["cycles"]) == 50
    assert saved["cycles"][0]["cycle_number"] == 22
    assert len(telemetry["causal_graph"]["nodes"]) == 150
