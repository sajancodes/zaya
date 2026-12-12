"""High-Performance Semantic Vector Memory & Associative Graph for Zaya.
Created and developed by Sajan Rai.

Provides fast, zero-dependency subword/token hashing vector embeddings with
cosine similarity search, SQLite persistence, and associative relationship linking.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import struct
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

from core.runtime_paths import mutable_path

logger = logging.getLogger(__name__)

DEFAULT_VECTOR_DIM = 256
_DEFAULT_DB_PATH = mutable_path(Path(__file__).resolve().parent / "vector_memory.db")

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS vectors (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    text TEXT NOT NULL,
    dim INTEGER NOT NULL,
    embedding BLOB NOT NULL,
    metadata_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vectors_cat ON vectors(category);

CREATE TABLE IF NOT EXISTS vector_edges (
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    similarity REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_id, target_id)
);
"""


def _hash_feature(feature: str, dim: int) -> Tuple[int, float]:
    """Map a text feature into a fixed index and sign via deterministic hashing."""
    digest = hashlib.md5(feature.encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], byteorder="big") % dim
    sign = 1.0 if (digest[4] & 1) == 0 else -1.0
    return idx, sign


def compute_embedding(text: str, dim: int = DEFAULT_VECTOR_DIM) -> List[float]:
    """Compute normalized subword and token hashing vector representation."""
    vec = [0.0] * dim
    clean = re.sub(r"[^\w\s]", " ", text.lower()).strip()
    # Light stemming: "cats" and "cat" are the same concept.
    words = [(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
             for w in clean.split() if w]
    if not words:
        return vec

    # Word unigrams and bigrams
    for i, w in enumerate(words):
        idx, sign = _hash_feature(f"w:{w}", dim)
        vec[idx] += sign * 2.0

        if i + 1 < len(words):
            bi = f"{w}_{words[i+1]}"
            idx_bi, sign_bi = _hash_feature(f"bi:{bi}", dim)
            vec[idx_bi] += sign_bi * 1.5

        # Subword character n-grams (3 to 5 chars) for typo resilience & root matching
        padded = f"<{w}>"
        for n in (3, 4, 5):
            for j in range(len(padded) - n + 1):
                ngram = padded[j:j+n]
                n_idx, n_sign = _hash_feature(f"ng:{ngram}", dim)
                vec[n_idx] += n_sign * 0.8

    # L2 normalize
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-9:
        vec = [v / norm for v in vec]
    return vec


def _pack_vector(vec: List[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack_vector(blob: bytes, dim: int) -> List[float]:
    return list(struct.unpack(f"{dim}f", blob))


class SemanticVectorMemory:
    """Thread-safe persistent semantic vector store and associative knowledge graph."""

    def __init__(self, db_path: Optional[Path | str] = None, dim: int = DEFAULT_VECTOR_DIM) -> None:
        self.path = Path(db_path) if db_path else _DEFAULT_DB_PATH
        self.dim = dim
        self._lock = threading.RLock()
        self._init_db()
        self._reconcile_dimensions()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=10.0)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.executescript(_SCHEMA)
                con.commit()
            finally:
                con.close()

    def _reconcile_dimensions(self) -> None:
        """Re-embed rows written with a different dimension at startup.

        Comparing a query of one width with a stored vector of another is
        either a shape error (numpy) or a silently truncated dot product
        (pure Python), both of which corrupt ranking.
        """
        with self._lock:
            con = self._connect()
            try:
                mismatches = con.execute(
                    "SELECT id, text, dim FROM vectors WHERE dim != ?", (self.dim,)
                ).fetchall()
                for row in mismatches:
                    try:
                        vec = compute_embedding(row["text"], self.dim)
                        con.execute(
                            "UPDATE vectors SET dim = ?, embedding = ? WHERE id = ?",
                            (self.dim, _pack_vector(vec), row["id"]),
                        )
                    except Exception as exc:
                        logger.warning("Dropping incompatible vector row %s (dim %s): %s",
                                       row["id"], row["dim"], exc)
                        con.execute(
                            "DELETE FROM vector_edges WHERE source_id = ? OR target_id = ?",
                            (row["id"], row["id"]),
                        )
                        con.execute("DELETE FROM vectors WHERE id = ?", (row["id"],))
                if mismatches:
                    con.commit()
            finally:
                con.close()

    def add(
        self,
        text: str,
        category: str = "general",
        metadata: Optional[dict[str, Any]] = None,
        doc_id: Optional[str] = None,
        edge_min_sim: float = 0.50,
    ) -> str:
        """Add or update a document in semantic vector memory."""
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("Document text cannot be empty.")

        cat = category.strip().lower()
        if not doc_id:
            # Deterministic ID based on normalized category and text
            doc_id = hashlib.sha256(f"{cat}:{clean_text}".encode("utf-8")).hexdigest()[:16]

        vec = compute_embedding(clean_text, self.dim)
        blob = _pack_vector(vec)
        now = time.time()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    INSERT INTO vectors (id, category, text, dim, embedding, metadata_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        category=excluded.category,
                        text=excluded.text,
                        dim=excluded.dim,
                        embedding=excluded.embedding,
                        metadata_json=excluded.metadata_json,
                        updated_at=excluded.updated_at
                    """,
                    (doc_id, cat, clean_text, self.dim, blob, meta_json, now, now),
                )
                con.commit()
                # Auto-link associative neighbors with cosine similarity >= edge_min_sim
                self._update_associative_edges(con, doc_id, vec, min_sim=edge_min_sim)
                con.commit()
            finally:
                con.close()

        return doc_id

    def _update_associative_edges(self, con: sqlite3.Connection, doc_id: str, vec: List[float], min_sim: float = 0.50) -> None:
        """Compute associative edges between the new doc and existing items."""
        # An updated document must not keep edges earned by its old text.
        con.execute("DELETE FROM vector_edges WHERE source_id=? OR target_id=?", (doc_id, doc_id))
        rows = con.execute("SELECT id, dim, embedding FROM vectors WHERE id != ?", (doc_id,)).fetchall()
        now = time.time()
        for r in rows:
            other_id = r["id"]
            if int(r["dim"]) != len(vec):
                continue  # mixed-dimension row: never compare across widths
            try:
                other_vec = _unpack_vector(r["embedding"], r["dim"])
            except (struct.error, TypeError) as exc:
                logger.warning("Skipping associative link to %s: %s", other_id, exc)
                continue
            sim = self._cosine_similarity(vec, other_vec)
            if sim >= min_sim:
                con.execute(
                    """
                    INSERT INTO vector_edges (source_id, target_id, similarity, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(source_id, target_id) DO UPDATE SET
                        similarity=excluded.similarity,
                        updated_at=excluded.updated_at
                    """,
                    (doc_id, other_id, sim, now),
                )
                con.execute(
                    """
                    INSERT INTO vector_edges (source_id, target_id, similarity, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(source_id, target_id) DO UPDATE SET
                        similarity=excluded.similarity,
                        updated_at=excluded.updated_at
                    """,
                    (other_id, doc_id, sim, now),
                )

    def _cosine_similarity(self, v1: List[float], v2: List[float]) -> float:
        """True cosine similarity (safe for non-unit legacy/corrupt blobs)."""
        if len(v1) != len(v2) or not v1:
            return 0.0
        if _HAS_NUMPY:
            dot = float(np.dot(v1, v2))
            n1 = float(np.linalg.norm(v1))
            n2 = float(np.linalg.norm(v2))
        else:
            dot = sum(a * b for a, b in zip(v1, v2))
            n1 = math.sqrt(sum(a * a for a in v1))
            n2 = math.sqrt(sum(b * b for b in v2))
        if n1 <= 0.0 or n2 <= 0.0:
            return 0.0
        return dot / (n1 * n2)

    def search(
        self,
        query: str,
        category: Optional[str] = None,
        top_k: int = 5,
        min_score: float = 0.20,
    ) -> List[dict[str, Any]]:
        """Semantic search returning top-k matching documents by cosine similarity."""
        clean_q = query.strip()
        if not clean_q:
            return []
        top_k = max(0, min(5, int(top_k)))  # owner-recall cap: at most five

        # A query vector must match the width of the row it is compared with.
        # Normally all rows have self.dim, but a database written by an older
        # build can still contain other widths until _reconcile_dimensions runs.
        q_cache: dict[int, List[float]] = {}

        def query_vector(dim: int) -> List[float]:
            if dim not in q_cache:
                q_cache[dim] = compute_embedding(clean_q, dim)
            return q_cache[dim]

        with self._lock:
            con = self._connect()
            try:
                if category:
                    rows = con.execute(
                        "SELECT id, category, text, dim, embedding, metadata_json, created_at, updated_at FROM vectors WHERE category = ?",
                        (category.strip().lower(),),
                    ).fetchall()
                else:
                    rows = con.execute(
                        "SELECT id, category, text, dim, embedding, metadata_json, created_at, updated_at FROM vectors"
                    ).fetchall()

                if not rows:
                    return []

                scored: List[Tuple[float, sqlite3.Row]] = []
                dims = {int(r["dim"]) for r in rows}
                # Batch path only when every blob is readable at this width;
                # one truncated row must fall back to the per-row path, not
                # crash the whole search.
                batchable = (len(dims) == 1 and all(
                    r["embedding"] is not None and len(r["embedding"]) == next(iter(dims)) * 4
                    for r in rows))
                if _HAS_NUMPY and len(rows) > 32 and batchable:
                    # Vectorized batch cosine similarity (one common width),
                    # norm-divided so scaled legacy blobs cannot exceed 1.0.
                    dim = next(iter(dims))
                    matrix = np.array([_unpack_vector(r["embedding"], dim) for r in rows], dtype=np.float32)
                    q_arr = np.array(query_vector(dim), dtype=np.float32)
                    row_norms = np.linalg.norm(matrix, axis=1)
                    q_norm = float(np.linalg.norm(q_arr))
                    sims = np.dot(matrix, q_arr) / np.maximum(row_norms * q_norm, 1e-12)
                    for sim, row in zip(sims, rows):
                        if sim >= min_score:
                            scored.append((float(sim), row))
                else:
                    for r in rows:
                        dim = int(r["dim"])
                        try:
                            doc_vec = _unpack_vector(r["embedding"], dim)
                        except (struct.error, TypeError) as exc:
                            logger.warning("Skipping vector row %s with unreadable embedding: %s", r["id"], exc)
                            continue
                        sim = self._cosine_similarity(query_vector(dim), doc_vec)
                        if sim >= min_score:
                            scored.append((sim, r))

                scored.sort(key=lambda x: x[0], reverse=True)
                results: List[dict[str, Any]] = []

                for sim, r in scored[:top_k]:
                    meta = {}
                    if r["metadata_json"]:
                        try:
                            meta = json.loads(r["metadata_json"])
                        except Exception:
                            pass

                    # Fetch associative neighbors
                    edge_rows = con.execute(
                        "SELECT target_id, similarity FROM vector_edges WHERE source_id = ? ORDER BY similarity DESC LIMIT 3",
                        (r["id"],),
                    ).fetchall()
                    neighbors = [{"target_id": er["target_id"], "similarity": round(er["similarity"], 3)} for er in edge_rows]

                    results.append({
                        "id": r["id"],
                        "category": r["category"],
                        "text": r["text"],
                        "score": round(sim, 4),
                        "metadata": meta,
                        "neighbors": neighbors,
                        "updated_at": r["updated_at"],
                    })

                return results
            finally:
                con.close()

    def get(self, doc_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            con = self._connect()
            try:
                r = con.execute(
                    "SELECT id, category, text, metadata_json, created_at, updated_at FROM vectors WHERE id = ?",
                    (doc_id,),
                ).fetchone()
                if not r:
                    return None
                meta = {}
                if r["metadata_json"]:
                    try:
                        meta = json.loads(r["metadata_json"])
                    except Exception:
                        pass
                return {
                    "id": r["id"],
                    "category": r["category"],
                    "text": r["text"],
                    "metadata": meta,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            finally:
                con.close()

    def delete(self, doc_id: str) -> bool:
        with self._lock:
            con = self._connect()
            try:
                con.execute("DELETE FROM vector_edges WHERE source_id = ? OR target_id = ?", (doc_id, doc_id))
                cur = con.execute("DELETE FROM vectors WHERE id = ?", (doc_id,))
                con.commit()
                return cur.rowcount > 0
            finally:
                con.close()


# Singleton instance
_vector_mem: Optional[SemanticVectorMemory] = None
_vm_lock = threading.Lock()


def get_vector_memory() -> SemanticVectorMemory:
    global _vector_mem
    with _vm_lock:
        if _vector_mem is None:
            _vector_mem = SemanticVectorMemory()
        return _vector_mem
