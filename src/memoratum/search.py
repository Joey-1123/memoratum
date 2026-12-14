# Memoratum — self-hosted context infrastructure for AI agents.
# Copyright (C) 2026 Memoratum contributors
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Hybrid retrieval: cosine vector leg + keyword leg, fused with RRF.

Candidate types: chunks (documents mode) and facts rendered as
"subject predicate object" (memories mode); hybrid searches both.
Phase 2 ceiling: fact embeddings computed per search (batched, one call);
brute-force cosine (upgrade path is sqlite-vec vec0). container_tag filter
is mandatory.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import struct
import time
from collections.abc import Sequence
from typing import Any

from memoratum import db
from memoratum.embeddings import Embedder
from memoratum.facts import list_facts
from memoratum.rerank import STOPWORDS, HeuristicReranker, Reranker
from memoratum.vectorstore import VectorStore

_RRF_K = 60


def pack_vector(vec: list[float]) -> bytes:
    import struct

    return struct.pack(f"{len(vec)}f", *vec)


def _unpack_view(blob: bytes) -> memoryview:
    """Zero-copy float32 view of a packed vector.

    ``list(struct.unpack(...))`` allocated a Python float per component on every
    row, which was measurable at corpus scale. Scoring reads through the view.
    """
    return memoryview(blob).cast("f")


def _unpack(blob: bytes) -> list[float]:
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


# Above this many chunk candidates, the vector leg is bounded by the FTS5 leg
# instead of scoring the whole corpus. Below it, scoring everything is cheap and
# costs no recall, so the corpus is left alone -- most self-hosted deployments
# never reach this and keep exact semantic behaviour.
PREFILTER_MIN_CANDIDATES = 512


def prefilter_min_candidates() -> int:
    """Threshold at which the FTS5 leg bounds the candidate set.

    Operator-tunable because it is a recall/latency trade-off, and tunable is what
    makes it measurable: set it very high to disable bounding and compare recall
    against the eval harness.
    """
    raw = os.environ.get("MEMORATUM_SEARCH_PREFILTER_MIN", "").strip()
    if not raw:
        return PREFILTER_MIN_CANDIDATES
    try:
        return max(0, int(raw))
    except ValueError:
        return PREFILTER_MIN_CANDIDATES


# How many FTS5 hits may reach vector scoring. Roughly limit*20, floored so that
# short result sets are still well covered.
PREFILTER_FLOOR = 200


def _width(blob: bytes) -> int:
    """Vector width from a packed float32 blob, or 0 if it is not one."""
    return len(blob) // 4 if blob else 0


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity over any float sequence, memoryview included."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def _fact_text(fact: dict[str, Any]) -> str:
    return f"{fact['subject']} {fact['predicate']} {fact['object']}"


def _token_overlap(query: str, text: str) -> float:
    qtokens = {t.lower() for t in query.split()} - STOPWORDS
    if not qtokens:
        return 0.0
    ttokens = {t.lower() for t in text.split()}
    return len(qtokens & ttokens) / len(qtokens)


def merge_hits(batches: list[list[dict[str, Any]]], *, limit: int) -> list[dict[str, Any]]:
    """Merge per-query hit lists, keeping each id once at its best similarity."""
    best: dict[str, dict[str, Any]] = {}
    for batch in batches:
        for hit in batch:
            prev = best.get(hit["id"])
            if prev is None or hit.get("similarity", 0) > prev.get("similarity", 0):
                best[hit["id"]] = hit
    return sorted(best.values(), key=lambda h: h.get("similarity", 0), reverse=True)[:limit]


def search_memory_records(
    conn: sqlite3.Connection,
    embedder: Embedder,
    query: str,
    *,
    container_tag: str,
    org_id: str | None = None,
    project_id: str | None = None,
    limit: int = 10,
    threshold: float = 0.0,
    filters: dict[str, Any] | None = None,
    show_expired: bool = False,
) -> list[dict[str, Any]]:
    """Search canonical memory records without mixing in document chunks."""
    memories = db.list_memories(
        conn,
        container_tag,
        org_id=org_id,
        project_id=project_id,
        show_expired=show_expired,
    )
    if filters:
        entity_fields = {"user_id", "agent_id", "app_id", "run_id"}
        metadata_filters = {
            key: value for key, value in filters.items() if key not in entity_fields
        }
        if metadata_filters:
            memories = [
                memory
                for memory in memories
                if all(
                    memory["metadata"].get(key) == value for key, value in metadata_filters.items()
                )
            ]
    if not memories:
        return []
    query_vector = embedder.embed([query])[0]
    vectors = embedder.embed([memory["text"] for memory in memories])
    hits = []
    for memory, vector in zip(memories, vectors, strict=True):
        score = max(_cosine(query_vector, vector), _token_overlap(query, memory["text"]))
        if score < threshold:
            continue
        hits.append(
            {
                "id": memory["id"],
                "memory": memory["text"],
                "similarity": round(score, 6),
                "metadata": memory["metadata"],
                "created_at": memory["created_at"],
                "updated_at": memory["updated_at"],
            }
        )
    hits.sort(key=lambda hit: (-hit["similarity"], hit["id"]))
    return hits[: max(0, limit)]


def expand_query(llm, query: str, *, variants: int = 2) -> list[str]:
    """LLM-generated alternative queries; falls back to [query] on any failure."""
    import json as _json

    try:
        raw = llm.complete(
            "Generate alternative search queries that would find documents relevant"
            " to the user's question. Include synonym and more-specific versions."
            f' Return a JSON object like {{"queries": ["...", "..."]}} with at most {variants} items.',
            query[:500],
        )
        items = _json.loads(raw).get("queries")
        cleaned = [q.strip() for q in items if isinstance(q, str) and q.strip()][:variants]
        return [query, *cleaned] if cleaned else [query]
    except Exception:  # noqa: BLE001 — any expansion failure falls back to [query]
        return [query]


def search(
    conn: sqlite3.Connection,
    embedder: Embedder,
    query: str,
    *,
    container_tag: str,
    org_id: str | None = None,
    project_id: str | None = None,
    limit: int = 10,
    threshold: float = 0.0,
    min_similarity: float = 0.0,
    keyword_limit: int = 50,
    search_mode: str = "hybrid",
    filters: dict[str, Any] | None = None,
    rerank: bool = False,
    reranker: Reranker | None = None,
    vector_store: VectorStore | None = None,
) -> list[dict[str, Any]]:
    """Hybrid chunk+fact retrieval, fused with RRF and scored per rank.

    ``threshold`` filters the *fused* score (small numbers: 0.01-0.017 for a
    match), while ``min_similarity`` is an absolute floor on the raw vector
    similarity. A candidate below that floor is not a vector match, but it is
    still returned if the keyword leg matched it, so lexical recall is never
    weakened by asking for semantic precision.
    """
    want_chunks = search_mode in ("hybrid", "documents")
    want_facts = search_mode in ("hybrid", "memories")

    def _matches(meta: dict[str, Any]) -> bool:
        return not filters or all(meta.get(k) == v for k, v in filters.items())

    texts: dict[str, str] = {}
    kinds: dict[str, str] = {}
    stamped: dict[str, float] = {}
    now = time.time()
    # Chunk embeddings persisted at ingest, keyed by chunk key. Reused instead
    # of re-embedding the corpus on every query.
    stored_vectors: dict[str, bytes] = {}
    if want_chunks:
        doc_where = "d.container_tag = ? AND (d.expires_at IS NULL OR d.expires_at > ?)"
        doc_params: tuple[Any, ...] = (container_tag, now)
        if org_id is not None:
            doc_where += " AND d.org_id = ?"
            doc_params += (org_id,)
        if project_id is not None:
            doc_where += " AND d.project_id = ?"
            doc_params += (project_id,)

        # The FTS5 leg runs first so it can bound BOTH the vector scoring and the
        # row fetch. Previously every chunk row was read and json.loads'd before
        # any ranking happened, so bounding only the scoring left the real cost --
        # per-row parsing -- untouched.
        lexical_ids: list[int] = []
        kw_hits: list[Any] = []
        if want_chunks:
            kw_hits = db.keyword_search(
                conn,
                query,
                container_tag=container_tag,
                org_id=org_id,
                project_id=project_id,
                limit=keyword_limit,
            )
            total_chunks = conn.execute(
                "SELECT COUNT(*) FROM chunks c"
                " JOIN documents d ON d.id = c.document_id"
                f" WHERE {doc_where}",
                doc_params,
            ).fetchone()[0]
            if total_chunks > prefilter_min_candidates() and kw_hits:
                lexical_ids = [int(r["id"]) for r in kw_hits]
                doc_where += f" AND c.id IN ({','.join('?' * len(lexical_ids))})"
                doc_params = (*doc_params, *lexical_ids)

        rows = conn.execute(
            "SELECT c.id, c.text, c.embedding, c.created_at, d.metadata FROM chunks c"
            " JOIN documents d ON d.id = c.document_id"
            f" WHERE {doc_where}",
            doc_params,
        ).fetchall()
        for r in rows:
            if not _matches(json.loads(r["metadata"] or "{}")):
                continue
            key = f"chunk_{r['id']}"
            texts[key] = r["text"]
            kinds[key] = "chunk"
            stamped[key] = r["created_at"]
            # Ingest already persists this. It used to be SELECTed and thrown away,
            # so every search re-embedded the entire corpus -- 157 provider calls at
            # 10k chunks, given batch_size 64.
            if r["embedding"]:
                stored_vectors[key] = bytes(r["embedding"])
    fact_list: list[dict[str, Any]] = []
    fact_keys: dict[str, str] = {}
    fact_texts: dict[str, str] = {}
    if want_facts:
        candidates = [
            f
            for f in list_facts(conn, container_tag, org_id=org_id, project_id=project_id)
            if _matches(f["metadata"])
        ]
        for f in candidates:
            memory = db.resolve_memory_reference(conn, f["id"])
            if memory is None or memory.get("state") == "deleted":
                continue
            expires_at = memory.get("expires_at")
            if expires_at is not None and float(expires_at) <= now:
                continue
            fact_list.append(f)
            key = str(memory["id"])
            fact_keys[f["id"]] = key
            fact_texts[f["id"]] = str(memory["text"])
            texts[key] = str(memory["text"])
            kinds[key] = "memory"
            stamped[key] = float(memory.get("updated_at") or memory.get("created_at") or now)

    scores: dict[str, float] = {}
    kw_ranked: list[tuple[str, float]] = []
    vec_items: list[tuple[str, list[float]]] = []
    qvec: list[float] | None = None
    store_ranked: list[tuple[str, float]] = []
    if vector_store is not None and want_chunks:
        try:
            qvec = embedder.embed([query])[0]
            store_hits = vector_store.query(
                qvec,
                container_tag=container_tag,
                org_id=org_id,
                project_id=project_id,
                limit=max(limit * 3, keyword_limit),
                filters=filters,
            )
            for hit in store_hits:
                key = f"chunk_{hit.id}"
                if key not in texts or not _matches(hit.metadata):
                    continue
                if hit.text:
                    texts[key] = hit.text
                stamped.setdefault(key, hit.created_at or now)
                store_ranked.append((key, hit.score))
        except Exception:  # noqa: BLE001 — an unavailable index falls back to SQLite search
            store_ranked = []
    store_ranked.sort(key=lambda item: item[1], reverse=True)
    if min_similarity > 0.0:
        # A store score is a similarity in the store's own space; below the floor
        # it is not a candidate, but a keyword match can still return the document.
        store_ranked = [item for item in store_ranked if item[1] >= min_similarity]
    for rank, (key, _similarity) in enumerate(store_ranked, start=1):
        scores[key] = scores.get(key, 0.0) + 0.6 / (_RRF_K + rank)

    # Bound the vector leg with the FTS5 leg when the corpus is large enough for it
    # to matter. Below PREFILTER_MIN_CANDIDATES everything is scored, so small
    # deployments keep exact semantic recall and pay nothing.
    chunk_keys = [k for k in texts if kinds[k] == "chunk"]

    if chunk_keys and not store_ranked:
        dims = len(qvec) if qvec is not None else None
        reusable: list[str] = []
        missing: list[str] = []
        for key in chunk_keys:
            blob = stored_vectors.get(key)
            # memoryview: no Python float allocated per component per row
            vector = _unpack_view(blob) if blob and (dims is None or _width(blob) == dims) else None
            if vector is None:
                missing.append(key)
            else:
                reusable.append(key)
                vec_items.append((key, vector))
        if missing:
            # Only rows without a usable stored vector cost a provider call.
            chunk_embs = embedder.embed([texts[k] for k in missing])
            vec_items.extend(zip(missing, chunk_embs, strict=True))
    if want_facts and fact_list:
        missing = [
            f
            for f in fact_list
            if f.get("embedding") is None or _fact_text(f) != fact_texts[f["id"]]
        ]
        for i in range(0, len(missing), 512):
            window = missing[i : i + 512]
            vecs = embedder.embed([fact_texts[f["id"]] for f in window])
            for f, vec in zip(window, vecs, strict=True):
                blob = pack_vector(vec)
                conn.execute("UPDATE facts SET embedding = ? WHERE id = ?", (blob, f["id"]))
                f["embedding"] = blob
            conn.commit()
        for f in fact_list:
            if f.get("embedding") is not None:
                vec_items.append((fact_keys[f["id"]], _unpack(bytes(f["embedding"]))))
    if texts:
        if qvec is None:
            qvec = embedder.embed([query])[0]
        vec_ranked = sorted(
            ((key, _cosine(qvec, emb)) for key, emb in vec_items),
            key=lambda t: t[1],
            reverse=True,
        )
        for rank, (key, similarity) in enumerate(vec_ranked, start=1):
            if min_similarity > 0.0 and similarity < min_similarity:
                continue
            scores[key] = scores.get(key, 0.0) + 0.6 / (_RRF_K + rank)

    if want_chunks:
        # kw_hits was already fetched above; do not run the FTS query twice.
        for r in kw_hits[:keyword_limit]:
            kw_ranked.append((f"chunk_{r['id']}", 1.0))
    if want_facts:
        scored = sorted(
            ((fact_keys[f["id"]], _token_overlap(query, fact_texts[f["id"]])) for f in fact_list),
            key=lambda t: t[1],
            reverse=True,
        )
        kw_ranked.extend([(key, s) for key, s in scored[:keyword_limit] if s > 0])
    for rank, (key, _s) in enumerate(
        sorted(kw_ranked, key=lambda t: t[1], reverse=True)[:keyword_limit], start=1
    ):
        if key in texts:
            scores[key] = scores.get(key, 0.0) + 0.4 / (_RRF_K + rank)

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if rerank:
        scorer = reranker or HeuristicReranker()
        now = time.time()
        pool = ranked[: max(limit * 3, limit)]
        rel = scorer.score(query, [texts[key] for key, _ in pool])
        rescored = []
        for (key, _score), relevance in zip(pool, rel, strict=True):
            age_days = max(0.0, now - stamped.get(key, now)) / 86400.0
            recency = 1.0 / (1.0 + age_days)
            rescored.append((relevance, recency, key))
        # relevance first, freshness breaks ties
        rescored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        ranked = [(key, rel) for rel, _rec, key in rescored]

    hits = []
    for key, score in ranked:
        if score < threshold:
            continue
        if kinds[key] == "memory":
            hits.append({"id": key, "memory": texts[key], "similarity": round(score, 6)})
        else:
            hits.append({"id": key, "chunk": texts[key], "similarity": round(score, 6)})
    return hits[:limit]
