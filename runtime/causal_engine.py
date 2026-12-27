"""Explicit causal-model storage backed by SQLite."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any


class CausalEngine:
    """Store and query cause → mechanism → effect models."""

    def __init__(self, db_path: str | Path) -> None:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS causal_models (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cause TEXT NOT NULL,
                mechanism TEXT NOT NULL,
                effect TEXT NOT NULL,
                confidence REAL NOT NULL,
                source TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(cause, mechanism, effect, source)
            )
            """
        )
        self._db.commit()

    def add_model(
        self,
        cause: str,
        mechanism: str,
        effect: str,
        confidence: float,
        source: str,
    ) -> int:
        """Insert or refresh one structured causal relationship."""
        fields = (cause.strip(), mechanism.strip(), effect.strip(), source.strip())
        if not all(fields):
            raise ValueError("cause, mechanism, effect, and source are required")
        if not 0 <= confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        cursor = self._db.execute(
            """
            INSERT INTO causal_models(
                cause, mechanism, effect, confidence, source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(cause, mechanism, effect, source) DO UPDATE SET
                confidence = excluded.confidence,
                created_at = excluded.created_at
            """,
            (*fields[:3], confidence, fields[3], time.time()),
        )
        self._db.commit()
        return int(cursor.lastrowid or 0)

    def list_models(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return newest/highest-confidence models for the graph view."""
        if limit < 1:
            raise ValueError("limit must be positive")
        rows = self._db.execute(
            """
            SELECT cause, mechanism, effect, confidence, source, created_at
            FROM causal_models
            ORDER BY created_at DESC, confidence DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "cause": row[0],
                "mechanism": row[1],
                "effect": row[2],
                "confidence": row[3],
                "source": row[4],
                "created_at": row[5],
            }
            for row in rows
        ]

    def close(self) -> None:
        self._db.close()
