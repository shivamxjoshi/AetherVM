"""Run one persistent cloud evolution cycle and publish bounded telemetry."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from runtime.causal_engine import CausalEngine
from runtime.config import load_config
from runtime.heartbeat_agent import HeartbeatAgent
from runtime.memory_manager import MemoryManager

LOGGER = logging.getLogger(__name__)
HISTORY_LIMIT = 50
REPOSITORIES = {
    "AetherVM": None,
    "AutoTune-WebLLM": "AutoTune-WebLLM",
    "EpistemeOS": "EpistemeOS",
    "Superpose": "Superpose",
    "EpistemeMCP": "EpistemeMCP",
}


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as source:
        return json.load(source)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    with temporary_path.open("w", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.write("\n")
    temporary_path.replace(path)


def _repository_shas(root: Path) -> dict[str, str | None]:
    shas: dict[str, str | None] = {}
    for name, relative_path in REPOSITORIES.items():
        path = root if relative_path is None else root / "repos" / relative_path
        if name == "AetherVM" and os.environ.get("AETHER_REPO_SHA"):
            shas[name] = os.environ["AETHER_REPO_SHA"]
            continue
        try:
            shas[name] = subprocess.check_output(
                ["git", "-C", str(path), "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            shas[name] = None
    return shas


def _validate_history(history: Any) -> dict[str, Any]:
    if not isinstance(history, dict):
        raise TypeError("Evolution history must be a JSON object")
    cycle_count = history.get("cycle_count", 0)
    cycles = history.get("cycles", [])
    queue = history.get("curiosity_queue", [])
    if not isinstance(cycle_count, int) or cycle_count < 0:
        raise ValueError("Evolution history cycle_count must be a non-negative integer")
    if not isinstance(cycles, list) or not isinstance(queue, list):
        raise TypeError("Evolution history cycles and curiosity_queue must be lists")
    return {
        "cycle_count": cycle_count,
        "cycles": cycles[-HISTORY_LIMIT:],
        "curiosity_queue": queue,
    }


def _causal_graph(models: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    nodes_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    edges = []
    for index, model in enumerate(models, start=1):
        model_nodes = []
        for kind in ("cause", "mechanism", "effect"):
            label = str(model[kind])
            key = (kind, label)
            node = nodes_by_key.get(key)
            if node is None:
                digest = hashlib.sha256(f"{kind}:{label}".encode()).hexdigest()[:12]
                node = {"id": f"{kind}:{digest}", "type": kind, "label": label}
                nodes_by_key[key] = node
            model_nodes.append(node)
        for source, target in itertools.pairwise(model_nodes):
            edges.append(
                {
                    "id": f"edge:{index}:{source['id']}:{target['id']}",
                    "source": source["id"],
                    "target": target["id"],
                    "confidence": model["confidence"],
                    "evidence_source": model["source"],
                }
            )
    return {"nodes": list(nodes_by_key.values()), "edges": edges}


def _collapse_history(cycles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decisions = []
    for cycle in cycles:
        for step in cycle.get("reasoning_trace", []):
            evaluation = step.get("evaluation")
            if not isinstance(evaluation, dict) or not evaluation.get("state"):
                continue
            decisions.append(
                {
                    "cycle": cycle["cycle_number"],
                    "step": step.get("step", "Evaluation"),
                    "state": evaluation["state"],
                    "winner": evaluation.get("winner"),
                    "confidence": evaluation.get("confidence"),
                    "timestamp": cycle["timestamp"],
                }
            )
    return decisions


def _run_cycle(
    root: Path,
    data_dir: Path,
    web_dir: Path,
    inject_topic: str | None = None,
    mcp_endpoint: str | None = None,
) -> dict[str, Any]:
    if inject_topic and len(inject_topic.strip()) > 240:
        raise ValueError("Injected topics must be at most 240 characters")
    data_dir.mkdir(parents=True, exist_ok=True)
    web_dir.mkdir(parents=True, exist_ok=True)
    history_path = data_dir / "evolution_history.json"
    history = _validate_history(_read_json(history_path, {}))
    config_path = root / "aether_config.yaml"
    config = load_config(config_path) if config_path.is_file() else load_config()
    endpoint = mcp_endpoint or os.environ.get(
        "AETHERVM_MCP_ENDPOINT",
        str(config.get("mcp_endpoint", "http://127.0.0.1:8000/mcp")),
    )
    limits = config.get("memory_limits", {})
    improvement = config.get("self_improvement", {})
    strategies_path = data_dir / "strategies.json"

    with tempfile.TemporaryDirectory(prefix="aethervm-cycle-") as temporary_dir:
        database_path = Path(temporary_dir) / "runtime.sqlite3"
        memory = MemoryManager(
            database_path,
            strategies_path,
            l1_max_items=int(limits.get("l1_max_items", 20)),
            l2_max_mb=float(limits.get("l2_max_mb", 50)),
            eviction_policy=str(limits.get("eviction_policy", "confidence_lru")),
            auto_tune_thresholds=bool(
                improvement.get("auto_tune_thresholds", True)
            ),
            min_collapse_confidence=float(
                improvement.get("min_collapse_confidence", 0.75)
            ),
        )
        causal_engine = CausalEngine(database_path)
        agent = HeartbeatAgent(
            memory,
            causal_engine,
            endpoint,
            heartbeat_interval_seconds=float(
                config.get("heartbeat_interval_seconds", 15)
            ),
        )
        try:
            for previous in history["cycles"]:
                model = previous.get("model")
                if isinstance(model, dict):
                    causal_engine.add_model(**model)
                memory.put(
                    f"cycle:{previous['cycle_number']}",
                    {
                        "topic": previous.get("topic", ""),
                        "model": model or {},
                        "reasoning_trace": previous.get("reasoning_trace", []),
                    },
                    confidence=float((model or {}).get("confidence", 0.5)),
                )
            agent.cycle_count = history["cycle_count"]
            if inject_topic and inject_topic.strip():
                agent.add_topic(inject_topic, uncertainty=1.0)
            for queued in history["curiosity_queue"]:
                if isinstance(queued, dict):
                    agent.add_topic(
                        str(queued.get("topic", "")),
                        float(queued.get("uncertainty", 0.5)),
                    )

            cycle = agent.run_cycle()
            cycle_number = history["cycle_count"] + 1
            timestamp = datetime.now(UTC).isoformat()
            cycle_record = {
                **cycle,
                "cycle_number": cycle_number,
                "timestamp": timestamp,
            }
            cycles = (history["cycles"] + [cycle_record])[-HISTORY_LIMIT:]
            current_history = {
                "cycle_count": cycle_number,
                "cycles": cycles,
                "curiosity_queue": agent.state()["curiosity_queue"],
            }
            _write_json(history_path, current_history)

            models = causal_engine.list_models(limit=HISTORY_LIMIT)
            memory_stats = memory.stats()
            strategies = memory.l3
            thresholds = dict(strategies["thresholds"])
            accuracies = [
                float(item.get("accuracy", 0))
                for item in cycles
                if isinstance(item.get("accuracy"), (int, float))
            ]
            graph = _causal_graph(models)
            telemetry = {
                "schema_version": 1,
                "cycle_count": cycle_number,
                "last_heartbeat_at": timestamp,
                "last_heartbeat_timestamp": cycle["timestamp"],
                "connected_repo_shas": _repository_shas(root),
                "causal_graph": {**graph, "models": models},
                "causal_models": models,
                "superpose_collapse_history": _collapse_history(cycles),
                "reasoning_traces": [
                    {
                        "cycle": item["cycle_number"],
                        "timestamp": item["timestamp"],
                        "topic": item["topic"],
                        "trace": item.get("reasoning_trace", []),
                    }
                    for item in cycles
                ],
                "recent_cycles": list(reversed(cycles)),
                "memory": memory_stats,
                "memory_stats": {
                    "L1": {
                        "items": memory_stats["l1_items"],
                        "max_items": memory_stats["l1_max_items"],
                    },
                    "L2": {
                        "items": memory_stats["l2_items"],
                        "bytes": memory_stats["l2_bytes"],
                        "max_bytes": memory_stats["l2_max_bytes"],
                    },
                    "L3": {
                        "cycles": memory_stats["l3_cycles"],
                        "history_limit": HISTORY_LIMIT,
                    },
                },
                "thresholds": thresholds,
                "self_tuned_metrics": {
                    "thresholds": thresholds,
                    "last_delta": strategies["last_delta"],
                    "recent_accuracy": accuracies[-20:],
                    "average_accuracy": (
                        sum(accuracies[-20:]) / len(accuracies[-20:])
                        if accuracies
                        else None
                    ),
                },
                "last_cycle": cycle_record,
                "mcp_connected": agent.mcp_connected,
                "mcp_error": agent.last_error,
            }
            _write_json(web_dir / "live_state.json", telemetry)
            return telemetry
        finally:
            memory.close()
            causal_engine.close()


def run_evolution(
    root: Path = PROJECT_ROOT,
    dry_run: bool = False,
    inject_topic: str | None = None,
    mcp_endpoint: str | None = None,
) -> dict[str, Any]:
    """Run a cycle, isolating all writes when ``dry_run`` is enabled."""
    root = root.resolve()
    if dry_run:
        with tempfile.TemporaryDirectory(prefix="aethervm-dry-run-") as temporary_dir:
            temporary_root = Path(temporary_dir)
            telemetry = _run_cycle(
                root,
                temporary_root / "data",
                temporary_root / "web",
                inject_topic=inject_topic,
                mcp_endpoint=mcp_endpoint,
            )
            LOGGER.info(
                "Dry run completed cycle #%s in %s mode",
                telemetry["cycle_count"],
                "MCP" if telemetry["mcp_connected"] else "standalone",
            )
            return telemetry
    return _run_cycle(
        root,
        root / "data",
        root / "web",
        inject_topic=inject_topic,
        mcp_endpoint=mcp_endpoint,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run an isolated cycle without changing repository state.",
    )
    arguments = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    topic = (
        os.environ.get("inject_topic")
        or os.environ.get("INJECT_TOPIC")
        or os.environ.get("AETHERVM_INJECT_TOPIC")
    )
    telemetry = run_evolution(
        dry_run=arguments.dry_run,
        inject_topic=topic,
    )
    print(
        json.dumps(
            {
                "cycle_count": telemetry["cycle_count"],
                "last_heartbeat_at": telemetry["last_heartbeat_at"],
                "mcp_connected": telemetry["mcp_connected"],
                "live_state": (
                    None
                    if arguments.dry_run
                    else str(PROJECT_ROOT / "web" / "live_state.json")
                ),
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
