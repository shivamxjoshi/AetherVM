"""Three-tier memory cache and adaptive strategy history."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any


class MemoryManager:
    """L1 in-memory cache, L2 SQLite cache, and L3 JSON strategy store."""

    def __init__(
        self,
        db_path: str | Path,
        l3_path: str | Path,
        l1_max_items: int = 20,
        l2_max_mb: float = 50,
        eviction_policy: str = "confidence_lru",
        auto_tune_thresholds: bool = True,
        min_collapse_confidence: float = 0.75,
    ) -> None:
        if l1_max_items < 1:
            raise ValueError("l1_max_items must be positive")
        if l2_max_mb <= 0:
            raise ValueError("l2_max_mb must be positive")
        if eviction_policy != "confidence_lru":
            raise ValueError(f"Unsupported eviction policy: {eviction_policy}")
        if not 0 <= min_collapse_confidence <= 1:
            raise ValueError("min_collapse_confidence must be between 0 and 1")
        self.db_path = Path(db_path)
        self.l3_path = Path(l3_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.l3_path.parent.mkdir(parents=True, exist_ok=True)
        self.l1_max_items = l1_max_items
        self.l2_max_bytes = int(l2_max_mb * 1024 * 1024)
        self.eviction_policy = eviction_policy
        self.auto_tune_thresholds = auto_tune_thresholds
        self.min_collapse_confidence = min_collapse_confidence
        self.l1: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                confidence REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        self._db.commit()
        self.evictions = 0
        self.l3 = self._load_l3()

    def _load_l3(self) -> dict[str, Any]:
        if not self.l3_path.exists():
            return {
                "cycles": [],
                "thresholds": {
                    "search": 0.35,
                    "collapse": self.min_collapse_confidence,
                },
                "last_delta": {},
            }
        with self.l3_path.open(encoding="utf-8") as store:
            data = json.load(store)
        if not isinstance(data, dict):
            raise TypeError("L3 strategy store must contain a JSON object")
        data.setdefault("cycles", [])
        data.setdefault("thresholds", {})
        data["thresholds"].setdefault("search", 0.35)
        data["thresholds"].setdefault("collapse", self.min_collapse_confidence)
        data.setdefault("last_delta", {})
        return data

    def _save_l3(self) -> None:
        temporary_path = self.l3_path.with_suffix(self.l3_path.suffix + ".tmp")
        with temporary_path.open("w", encoding="utf-8") as store:
            json.dump(self.l3, store, indent=2, sort_keys=True)
        temporary_path.replace(self.l3_path)

    def _l2_size_bytes(self) -> int:
        row = self._db.execute(
            "SELECT COALESCE(SUM(length(CAST(key AS BLOB)) + "
            "length(CAST(value AS BLOB))), 0) "
            "FROM memory_cache"
        ).fetchone()
        return int(row[0])

    def _evict_to_limit(self) -> int:
        evicted = 0
        while self._l2_size_bytes() > self.l2_max_bytes:
            row = self._db.execute(
                "SELECT key FROM memory_cache "
                "ORDER BY confidence ASC, updated_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                break
            self._db.execute("DELETE FROM memory_cache WHERE key = ?", (row[0],))
            self.l1.pop(row[0], None)
            evicted += 1
        if evicted:
            self._db.commit()
            self.evictions += evicted
        return evicted

    def _trim_l1(self) -> None:
        while len(self.l1) > self.l1_max_items:
            self.l1.popitem(last=False)

    def put(self, key: str, value: Any, confidence: float = 0.5) -> int:
        """Store a JSON-compatible value and return the number of L2 evictions."""
        if not key:
            raise ValueError("Memory key cannot be empty")
        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        with self._lock:
            self.l1[key] = value
            self.l1.move_to_end(key)
            self._trim_l1()
            self._db.execute(
                """
                INSERT INTO memory_cache(key, value, confidence, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    confidence = excluded.confidence,
                    updated_at = excluded.updated_at
                """,
                (key, encoded, confidence, time.time()),
            )
            self._db.commit()
            return self._evict_to_limit()

    def get(self, key: str) -> Any | None:
        """Return a cache item, refreshing its L1 recency on access."""
        with self._lock:
            if key in self.l1:
                self.l1.move_to_end(key)
                self._db.execute(
                    "UPDATE memory_cache SET updated_at = ? WHERE key = ?",
                    (time.time(), key),
                )
                self._db.commit()
                return self.l1[key]
            row = self._db.execute(
                "SELECT value FROM memory_cache WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            value = json.loads(row[0])
            self.l1[key] = value
            self.l1.move_to_end(key)
            self._trim_l1()
            self._db.execute(
                "UPDATE memory_cache SET updated_at = ? WHERE key = ?",
                (time.time(), key),
            )
            self._db.commit()
            return value

    def prune(self) -> int:
        """Enforce the configured L2 size cap and return evictions."""
        with self._lock:
            return self._evict_to_limit()

    def record_cycle(self, accuracy: float, detail: str = "") -> dict[str, float]:
        """Persist cycle accuracy and adapt bounded search/collapse thresholds."""
        if not 0 <= accuracy <= 1:
            raise ValueError("accuracy must be between 0 and 1")
        with self._lock:
            thresholds = self.l3["thresholds"]
            before = {
                "search": float(thresholds["search"]),
                "collapse": float(thresholds["collapse"]),
            }
            if self.auto_tune_thresholds:
                if accuracy < 0.6:
                    thresholds["search"] = max(0.15, before["search"] - 0.02)
                    thresholds["collapse"] = min(0.95, before["collapse"] + 0.02)
                elif accuracy >= 0.85:
                    thresholds["search"] = min(0.8, before["search"] + 0.01)
                    thresholds["collapse"] = max(
                        self.min_collapse_confidence, before["collapse"] - 0.01
                    )
                thresholds["collapse"] = max(
                    self.min_collapse_confidence,
                    min(0.95, float(thresholds["collapse"])),
                )
            after = {
                "search": float(thresholds["search"]),
                "collapse": float(thresholds["collapse"]),
            }
            delta = {
                key: round(after[key] - before[key], 4) for key in before
            }
            cycle = {
                "timestamp": time.time(),
                "accuracy": accuracy,
                "detail": detail,
                "threshold_delta": delta,
            }
            self.l3["cycles"].append(cycle)
            self.l3["cycles"] = self.l3["cycles"][-500:]
            self.l3["last_delta"] = delta
            self._save_l3()
            return delta

    def stats(self) -> dict[str, int | float]:
        with self._lock:
            count, = self._db.execute(
                "SELECT COUNT(*) FROM memory_cache"
            ).fetchone()
            return {
                "l1_items": len(self.l1),
                "l1_max_items": self.l1_max_items,
                "l2_items": int(count),
                "l2_bytes": self._l2_size_bytes(),
                "l2_max_bytes": self.l2_max_bytes,
                "l3_cycles": len(self.l3["cycles"]),
                "evictions": self.evictions,
            }

    def close(self) -> None:
        with self._lock:
            self._db.close()
