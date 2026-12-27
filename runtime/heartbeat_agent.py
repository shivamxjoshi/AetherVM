"""Autonomous curiosity queue and EpistemeMCP heartbeat client."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from runtime.causal_engine import CausalEngine
from runtime.memory_manager import MemoryManager

LOGGER = logging.getLogger(__name__)
MCP_REQUEST_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Curiosity:
    topic: str
    uncertainty: float
    queued_at: float


class HeartbeatAgent:
    """Runs investigation cycles and degrades safely to local simulation."""

    def __init__(
        self,
        memory: MemoryManager,
        causal_engine: CausalEngine,
        mcp_endpoint: str,
        heartbeat_interval_seconds: float = 15,
    ) -> None:
        if heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat interval must be positive")
        self.memory = memory
        self.causal_engine = causal_engine
        self.mcp_endpoint = mcp_endpoint
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self._queue: list[Curiosity] = []
        self._queue_lock = threading.Lock()
        self._cycle_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.enabled = False
        self.cycle_count = 0
        self.mcp_connected = False
        self.last_cycle: dict[str, Any] | None = None
        self._history: list[dict[str, Any]] = []
        self.last_error: str | None = None
        self.total_evictions = 0

    def add_topic(self, topic: str, uncertainty: float = 0.5) -> None:
        topic = topic.strip()
        if not topic:
            raise ValueError("topic cannot be empty")
        if not 0 <= uncertainty <= 1:
            raise ValueError("uncertainty must be between 0 and 1")
        with self._queue_lock:
            self._queue.append(Curiosity(topic, uncertainty, time.time()))

    def _next_topic(self) -> Curiosity:
        with self._queue_lock:
            if not self._queue:
                return Curiosity(
                    "How does feedback improve a system?",
                    0.5,
                    time.time(),
                )
            selected = max(
                self._queue,
                key=lambda curiosity: (curiosity.uncertainty, -curiosity.queued_at),
            )
            self._queue.remove(selected)
            return selected

    @staticmethod
    def _parse_mcp_result(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise TypeError("MCP response must be a JSON object")
        if "error" in payload:
            raise RuntimeError(f"MCP returned an error: {payload['error']}")
        result = payload.get("result", payload)
        if isinstance(result, dict) and result.get("isError"):
            details = [
                item["text"]
                for item in result.get("content", [])
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            message = "; ".join(details) or "unspecified tool error"
            raise RuntimeError(f"MCP tool returned an error: {message}")
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        if isinstance(structured, dict):
            return structured
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    try:
                        decoded = json.loads(item["text"])
                    except json.JSONDecodeError:
                        continue
                    if isinstance(decoded, dict):
                        return decoded
        if isinstance(result, dict):
            return result
        raise ValueError("MCP response did not contain a structured result")

    def _call_mcp(self, topic: str) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

        def post(payload: dict[str, Any]) -> tuple[str, Any]:
            request = urllib.request.Request(
                self.mcp_endpoint,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(
                request,
                timeout=MCP_REQUEST_TIMEOUT_SECONDS,
            ) as response:
                return response.read().decode("utf-8"), response.headers

        initialize_body, initialize_headers = post(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "AetherVM", "version": "1.0"},
                },
            }
        )
        session_id = initialize_headers.get("Mcp-Session-Id")
        protocol_version = "2025-03-26"
        if initialize_body.strip():
            initialized = self._decode_mcp_payload(initialize_body)
            if "error" in initialized:
                raise RuntimeError(f"MCP initialization failed: {initialized['error']}")
            negotiated_version = initialized.get("result", {}).get("protocolVersion")
            if isinstance(negotiated_version, str):
                protocol_version = negotiated_version
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        headers["MCP-Protocol-Version"] = protocol_version
        post(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
        )
        request_body = {
            "jsonrpc": "2.0",
            "id": self.cycle_count + 1,
            "method": "tools/call",
            "params": {
                "name": "investigate_and_learn",
                "arguments": {
                    "query": topic,
                    "hypotheses": [
                        f"{topic} is primarily explained by feedback.",
                        f"{topic} is primarily explained by external conditions.",
                        f"{topic} results from multiple interacting mechanisms.",
                    ],
                },
            },
        }
        body, _ = post(request_body)
        payload = self._decode_mcp_payload(body)
        result = self._parse_mcp_result(payload)
        self.mcp_connected = True
        return result

    @staticmethod
    def _decode_mcp_payload(body: str) -> dict[str, Any]:
        if any(line.startswith("data:") for line in body.splitlines()):
            events = [
                line[5:].strip()
                for line in body.splitlines()
                if line.startswith("data:") and line[5:].strip() != "[DONE]"
            ]
            if not events:
                raise ValueError("MCP returned an empty event stream")
            body = events[-1]
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise TypeError("MCP response must be a JSON object")
        return payload

    @staticmethod
    def _standalone_result(topic: str) -> dict[str, Any]:
        return {
            "cause": f"Investigation requested: {topic}",
            "mechanism": (
                "Standalone mode combines available memory with a provisional "
                "heuristic; it does not claim an external source."
            ),
            "effect": "A provisional model is stored for later refinement.",
            "confidence": 0.35,
            "accuracy": 0.35,
            "source": "standalone_simulation",
            "answer": "EpistemeMCP is unavailable; a provisional local model was recorded.",
        }

    def _investigate(self, topic: str) -> dict[str, Any]:
        try:
            result = self._call_mcp(topic)
            self.mcp_connected = True
            self.last_error = None
            return result
        except (
            OSError,
            TimeoutError,
            urllib.error.URLError,
            json.JSONDecodeError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as error:
            self.mcp_connected = False
            self.last_error = str(error)
            LOGGER.info("EpistemeMCP unavailable; using standalone mode: %s", error)
            return self._standalone_result(topic)

    @staticmethod
    def _model_from_result(topic: str, result: dict[str, Any]) -> dict[str, Any]:
        causal = result.get("causal_model", result)
        if not isinstance(causal, dict):
            causal = {}
        winner = result.get("winner")
        state = result.get("state")
        hypotheses = result.get("hypotheses")
        mechanism = (
            causal.get("mechanism")
            or result.get("summary")
            or (winner if isinstance(winner, str) else None)
            or (
                hypotheses[0]
                if isinstance(hypotheses, list) and hypotheses
                else None
            )
            or "The investigation did not identify a distinguishing mechanism."
        )
        effect = (
            causal.get("effect")
            or result.get("answer")
            or (
                f"Investigation state: {state}."
                if state
                else "A candidate explanation was recorded for review."
            )
        )
        confidence = causal.get("confidence", result.get("confidence"))
        if confidence is None and isinstance(result.get("scores"), dict):
            confidence = result["scores"].get(winner)
        if confidence is None:
            confidence = 0.5
        return {
            "cause": str(causal.get("cause") or f"Investigation requested: {topic}"),
            "mechanism": str(mechanism),
            "effect": str(effect),
            "confidence": float(confidence),
            "source": str(result.get("source", result.get("mode", "EpistemeMCP"))),
        }

    def run_cycle(self) -> dict[str, Any]:
        """Run one complete heartbeat cycle, returning its observable result."""
        with self._cycle_lock:
            curiosity = self._next_topic()
            result = self._investigate(curiosity.topic)
            model = self._model_from_result(curiosity.topic, result)
            model["confidence"] = min(1.0, max(0.0, model["confidence"]))
            self.causal_engine.add_model(**model)
            evicted = self.memory.put(
                f"cycle:{self.cycle_count + 1}",
                {
                    "topic": curiosity.topic,
                    "result": result,
                    "model": model,
                },
                confidence=model["confidence"],
            )
            self.total_evictions += evicted
            self.total_evictions += self.memory.prune()
            accuracy = float(result.get("accuracy", model["confidence"]))
            accuracy = min(1.0, max(0.0, accuracy))
            delta = self.memory.record_cycle(accuracy, curiosity.topic)
            self.cycle_count += 1
            self.last_cycle = {
                "topic": curiosity.topic,
                "uncertainty": curiosity.uncertainty,
                "model": model,
                "accuracy": accuracy,
                "threshold_delta": delta,
                "evictions": self.total_evictions,
                "timestamp": time.time(),
                "mode": "mcp" if self.mcp_connected else "standalone",
                "answer": result.get("answer", result.get("summary", "")),
                "reasoning_trace": (
                    result.get("trace", [])
                    if isinstance(result.get("trace"), list)
                    else []
                ),
            }
            self._history.append(self.last_cycle)
            self._history = self._history[-40:]
            return self.last_cycle

    def start(self) -> None:
        if self.enabled and self._thread and self._thread.is_alive():
            return
        self.enabled = True
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="aethervm-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self.enabled = False
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.heartbeat_interval_seconds + 1)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_cycle()
            except Exception:
                LOGGER.exception("Heartbeat cycle failed")
                self.last_error = "Heartbeat cycle failed; see server log."
            self._stop.wait(self.heartbeat_interval_seconds)

    def state(self) -> dict[str, Any]:
        with self._queue_lock:
            queue = [
                {"topic": item.topic, "uncertainty": item.uncertainty}
                for item in sorted(
                    self._queue,
                    key=lambda item: (-item.uncertainty, item.queued_at),
                )
            ]
        return {
            "status": "ONLINE / AUTONOMOUS",
            "heartbeat_enabled": self.enabled,
            "mcp_connected": self.mcp_connected,
            "cycle_count": self.cycle_count,
            "last_cycle": self.last_cycle,
            "recent_cycles": list(reversed(self._history)),
            "last_error": self.last_error,
            "curiosity_queue": queue,
            "memory": self.memory.stats(),
            "thresholds": self.memory.l3["thresholds"],
            "last_delta": self.memory.l3["last_delta"],
            "recent_accuracy": [
                cycle["accuracy"] for cycle in self.memory.l3["cycles"][-20:]
            ],
        }
