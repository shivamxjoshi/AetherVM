"""Offline tests for AetherVM memory, causal models, and heartbeat behavior."""

from __future__ import annotations

import json
import time

from runtime.causal_engine import CausalEngine
from runtime.heartbeat_agent import HeartbeatAgent
from runtime.memory_manager import MemoryManager


def make_memory(tmp_path, **options):
    return MemoryManager(
        tmp_path / "memory.sqlite3",
        tmp_path / "strategies.json",
        **options,
    )


def test_l2_eviction_prefers_lower_confidence_then_recency(tmp_path):
    memory = make_memory(tmp_path, l2_max_mb=0.00015)
    memory.put("older-low", {"text": "a" * 45}, confidence=0.1)
    memory.put("newer-high", {"text": "b" * 45}, confidence=0.9)
    memory.put("incoming", {"text": "c" * 45}, confidence=0.8)

    assert memory.get("older-low") is None
    assert memory.get("newer-high") is not None
    assert memory.get("incoming") is not None
    assert memory.stats()["l2_bytes"] <= memory.l2_max_bytes
    assert memory.stats()["evictions"] == 1
    memory.close()


def test_l1_is_bounded_and_l2_remains_persistent(tmp_path):
    memory = make_memory(tmp_path, l1_max_items=2)
    memory.put("one", {"n": 1})
    memory.put("two", {"n": 2})
    memory.put("three", {"n": 3})

    assert list(memory.l1) == ["two", "three"]
    assert memory.get("one") == {"n": 1}
    assert len(memory.l1) == 2
    memory.close()


def test_l2_recency_refresh_preserves_recently_accessed_entry(tmp_path):
    memory = make_memory(tmp_path, l2_max_mb=0.00015)
    memory.put("first", {"text": "a" * 45}, confidence=0.5)
    time.sleep(0.002)
    memory.put("second", {"text": "b" * 45}, confidence=0.5)
    time.sleep(0.002)
    assert memory.get("first") is not None
    memory.put("third", {"text": "c" * 45}, confidence=0.5)

    assert memory.get("second") is None
    assert memory.get("first") is not None
    assert memory.get("third") is not None
    memory.close()


def test_causal_engine_inserts_and_queries_structured_models(tmp_path):
    graph = CausalEngine(tmp_path / "causal.sqlite3")
    graph.add_model(
        "Heating",
        "Thermal energy increases particle motion",
        "The material expands",
        0.82,
        "offline-test",
    )

    models = graph.list_models()
    assert len(models) == 1
    assert models[0]["cause"] == "Heating"
    assert models[0]["mechanism"].startswith("Thermal energy")
    assert models[0]["effect"] == "The material expands"
    assert models[0]["source"] == "offline-test"
    graph.close()


def test_low_accuracy_tunes_thresholds_without_crossing_minimum(tmp_path):
    memory = make_memory(tmp_path, min_collapse_confidence=0.75)
    delta = memory.record_cycle(0.2, "uncertain topic")

    assert delta["search"] < 0
    assert delta["collapse"] > 0
    assert memory.l3["thresholds"]["collapse"] >= 0.75
    stored = json.loads((tmp_path / "strategies.json").read_text())
    assert stored["cycles"][0]["accuracy"] == 0.2
    memory.close()


def test_heartbeat_runs_complete_offline_cycle(tmp_path):
    memory = make_memory(tmp_path)
    graph = CausalEngine(tmp_path / "memory.sqlite3")
    agent = HeartbeatAgent(memory, graph, "http://127.0.0.1:1/mcp")
    agent.add_topic("How do plants respond to light?", uncertainty=0.93)
    agent.add_topic("Lower-priority topic", uncertainty=0.25)

    cycle = agent.run_cycle()

    assert cycle["topic"] == "How do plants respond to light?"
    assert cycle["mode"] == "standalone"
    assert cycle["model"]["source"] == "standalone_simulation"
    assert agent.cycle_count == 1
    assert len(graph.list_models()) == 1
    assert memory.get("cycle:1")["topic"] == cycle["topic"]
    assert memory.l3["cycles"][0]["detail"] == cycle["topic"]
    assert agent.state()["curiosity_queue"][0]["topic"] == "Lower-priority topic"
    graph.close()
    memory.close()
