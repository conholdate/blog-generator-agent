from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np
from openai import OpenAI

from .retry import call_with_retries
from .text_utils import sha256_text
from .usage import UsageAccumulator


def encode_vector(vec: Sequence[float]) -> bytes:
    """float32 little-endian BLOB: ~4x smaller than the previous JSON text."""
    return np.asarray(vec, dtype="<f4").tobytes()


def decode_vector(raw: object) -> List[float]:
    """Read either storage format: float32 BLOB (current) or JSON text (legacy rows)."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return np.frombuffer(bytes(raw), dtype="<f4").astype(float).tolist()
    return list(json.loads(str(raw)))


class EmbeddingStore:
    def __init__(
        self,
        db_path: Path,
        client: OpenAI,
        model: str,
        usage: UsageAccumulator | None = None,
    ) -> None:
        self.db_path = db_path
        self.client = client
        self.model = model
        self.usage = usage
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # One connection for the store's lifetime instead of one per lookup/insert.
        self._con = sqlite3.connect(self.db_path)
        self._init_db()

    def _init_db(self) -> None:
        # `vector` keeps its declared TEXT type for compatibility with existing
        # databases; SQLite stores the BLOB values as-is.
        self._con.execute(
            """
            CREATE TABLE IF NOT EXISTS embeddings (
                key TEXT NOT NULL,
                model TEXT NOT NULL,
                vector TEXT NOT NULL,
                PRIMARY KEY (key, model)
            )
            """
        )
        self._con.commit()

    def embed(self, text: str) -> tuple[str, List[float]]:
        key = sha256_text(text)
        cached = self._get_cached(key)
        if cached is not None:
            return key, cached

        resp = call_with_retries(
            lambda: self.client.embeddings.create(model=self.model, input=text),
            what="Embedding request",
        )
        if self.usage is not None:
            self.usage.record_response(resp)
        vec = resp.data[0].embedding  # type: ignore[attr-defined]
        self._put_cached(key, vec)
        return key, vec

    def _get_cached(self, key: str) -> Optional[List[float]]:
        row = self._con.execute(
            "SELECT vector FROM embeddings WHERE key=? AND model=?",
            (key, self.model),
        ).fetchone()
        return decode_vector(row[0]) if row else None

    def _put_cached(self, key: str, vec: Sequence[float]) -> None:
        self._con.execute(
            "INSERT OR REPLACE INTO embeddings (key, model, vector) VALUES (?,?,?)",
            (key, self.model, encode_vector(vec)),
        )
        self._con.commit()

    def compact(self) -> int:
        """Rewrite legacy JSON-text rows as float32 BLOBs, then VACUUM. Returns rows converted."""
        rows = self._con.execute(
            "SELECT key, model, vector FROM embeddings WHERE typeof(vector) = 'text'"
        ).fetchall()
        for key, model, raw in rows:
            self._con.execute(
                "UPDATE embeddings SET vector=? WHERE key=? AND model=?",
                (encode_vector(decode_vector(raw)), key, model),
            )
        self._con.commit()
        if rows:
            self._con.execute("VACUUM")
        return len(rows)

    def close(self) -> None:
        self._con.close()


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    va = np.array(a, dtype=np.float32)
    vb = np.array(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom == 0.0:
        return 0.0
    return float(np.dot(va, vb) / denom)
