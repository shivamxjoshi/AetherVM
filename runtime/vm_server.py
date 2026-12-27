"""Standard-library HTTP server for the local AetherVM runtime."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from runtime.causal_engine import CausalEngine
from runtime.config import load_config
from runtime.heartbeat_agent import HeartbeatAgent
from runtime.memory_manager import MemoryManager

LOGGER = logging.getLogger(__name__)
WEB_ROOT = Path(__file__).resolve().parents[1] / "web"


def build_runtime(
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> tuple[MemoryManager, CausalEngine, HeartbeatAgent]:
    """Build the runtime services from YAML and a persistent data directory."""
    config = load_config(config_path) if config_path else load_config()
    limits = config.get("memory_limits", {})
    improvement = config.get("self_improvement", {})
    root = Path(data_dir or os.environ.get("AETHERVM_DATA_DIR", "~/.aethervm"))
    root = root.expanduser()
    memory = MemoryManager(
        root / "memory.sqlite3",
        root / "strategies.json",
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
    causal_engine = CausalEngine(root / "memory.sqlite3")
    agent = HeartbeatAgent(
        memory,
        causal_engine,
        str(config.get("mcp_endpoint", "http://127.0.0.1:8000/mcp")),
        float(config.get("heartbeat_interval_seconds", 15)),
    )
    return memory, causal_engine, agent


class AetherVMServer(ThreadingHTTPServer):
    """HTTP server with a shared heartbeat and memory runtime."""

    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        config_path: str | Path | None = None,
        data_dir: str | Path | None = None,
    ) -> None:
        self.memory, self.causal_engine, self.agent = build_runtime(
            config_path, data_dir
        )
        super().__init__(address, AetherVMHandler)

    def server_close(self) -> None:
        self.agent.stop()
        self.memory.close()
        self.causal_engine.close()
        super().server_close()


class AetherVMHandler(BaseHTTPRequestHandler):
    """Serve the PWA shell and small JSON API."""

    server: AetherVMServer
    max_body_bytes = 64 * 1024

    def log_message(self, format_string: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.address_string(), format_string % args)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("Invalid Content-Length") from error
        if length < 0 or length > self.max_body_bytes:
            raise ValueError("Request body must be at most 64 KiB")
        body = self.rfile.read(length)
        if not body:
            return {}
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise TypeError("Request JSON must be an object")
        return payload

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/api/state":
            state = self.server.agent.state()
            state["causal_models"] = len(self.server.causal_engine.list_models())
            self._send_json(state)
            return
        if path == "/api/causal-graph":
            self._send_json({"models": self.server.causal_engine.list_models()})
            return
        self._serve_static(path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self._read_json()
            if path == "/api/heartbeat/toggle":
                enabled = payload.get("enabled")
                if not isinstance(enabled, bool):
                    raise ValueError("enabled must be a boolean")
                if enabled:
                    self.server.agent.start()
                else:
                    self.server.agent.stop()
                self._send_json(self.server.agent.state())
                return
            if path == "/api/topic":
                topic = payload.get("topic")
                if not isinstance(topic, str):
                    raise ValueError("topic must be a string")
                uncertainty = float(payload.get("uncertainty", 0.5))
                self.server.agent.add_topic(topic, uncertainty)
                self._send_json(
                    {"queued": True, "state": self.server.agent.state()},
                    status=202,
                )
                return
            if path == "/api/memory/prune":
                evicted = self.server.memory.prune()
                self.server.agent.total_evictions += evicted
                self._send_json(
                    {
                        "evicted": evicted,
                        "memory": self.server.memory.stats(),
                    }
                )
                return
            self._send_json({"error": "Not found"}, status=404)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            self._send_json({"error": str(error)}, status=400)

    def _serve_static(self, path: str) -> None:
        relative = "index.html" if path in ("", "/") else path.lstrip("/")
        requested = (WEB_ROOT / relative).resolve()
        try:
            requested.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self._send_json({"error": "Not found"}, status=404)
            return
        if not requested.is_file():
            self._send_json({"error": "Not found"}, status=404)
            return
        content = requested.read_bytes()
        content_type = (
            "text/javascript; charset=utf-8"
            if requested.suffix == ".js"
            else None
        )
        self.send_response(200)
        self.send_header(
            "Content-Type",
            content_type or mimetypes.guess_type(str(requested))[0] or "application/octet-stream",
        )
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("AETHERVM_HOST", "127.0.0.1")
    port = int(os.environ.get("AETHERVM_PORT", "8080"))
    server = AetherVMServer((host, port))
    server.agent.start()
    LOGGER.info("AetherVM listening on http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Stopping AetherVM")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
