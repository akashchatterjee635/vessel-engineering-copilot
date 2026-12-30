"""Thin async data-access layer. Kept separate from graph.py so the
orchestration logic isn't tangled with SQL, and so these functions are
independently testable/mockable."""

import json
import math
import os
import re
import threading
import uuid
from typing import Any

import aiosqlite
from rank_bm25 import BM25Okapi

DB_PATH = os.environ.get("VESSEL_COPILOT_DB", "vessel_copilot.db")

_dense_index_lock = threading.RLock()
_dense_index_cache: dict[str, Any] = {"db_path": None, "signature": None, "index": None, "label_to_id": {}}


def _search_tokens(text: str) -> list[str]:
    """Tokenize text consistently for BM25 while preserving technical identifiers."""
    return re.findall(r"[a-z0-9][a-z0-9._/-]*", text.lower())


def _invalidate_dense_index() -> None:
    """Force a rebuild after document embeddings are inserted or updated."""
    with _dense_index_lock:
        _dense_index_cache.update(db_path=None, signature=None, index=None, label_to_id={})


def invalidate_document_vector_index() -> None:
    """Invalidate the process-local HNSW cache after a document embedding mutation."""
    _invalidate_dense_index()


async def _get_dense_index(db: aiosqlite.Connection):
    """Return a process-local HNSW index for stored document vectors, if available."""
    try:
        import numpy as np
        from usearch import DenseIndex, DenseMetric
    except (ImportError, OSError):
        return None, {}

    cursor = await db.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM documents WHERE embedding IS NOT NULL")
    count, max_rowid = await cursor.fetchone()
    signature = (count, max_rowid)
    with _dense_index_lock:
        if _dense_index_cache["db_path"] == DB_PATH and _dense_index_cache["signature"] == signature:
            return _dense_index_cache["index"], _dense_index_cache["label_to_id"]

    cursor = await db.execute("SELECT id, embedding FROM documents WHERE embedding IS NOT NULL ORDER BY rowid")
    rows = await cursor.fetchall()
    vectors: list[list[float]] = []
    label_to_id: dict[int, str] = {}
    dimensions: int | None = None
    for row in rows:
        try:
            vector = json.loads(row["embedding"])
            if not isinstance(vector, list) or not vector:
                continue
            vector = [float(value) for value in vector]
            if dimensions is None:
                dimensions = len(vector)
            if len(vector) != dimensions or not all(math.isfinite(value) for value in vector):
                continue
            label = len(label_to_id)
            vectors.append(vector)
            label_to_id[label] = row["id"]
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

    index = None
    if vectors:
        try:
            index = DenseIndex.init_ram(
                dimensions=dimensions,
                metric=DenseMetric.ANGULAR,
                connectivity=16,
            )
            index.insert(np.arange(len(vectors)), np.asarray(vectors, dtype=np.float32))
        except Exception:
            # Invalid or inconsistent vectors must not take down document retrieval.
            index = None

    with _dense_index_lock:
        _dense_index_cache.update(
            db_path=DB_PATH, signature=signature, index=index, label_to_id=label_to_id
        )
    return index, label_to_id


async def ensure_schema() -> None:
    """Apply additive SQLite migrations needed by the current application version.

    SQLite remains the single-instance development backend. Multi-replica production
    deployments must use the PostgreSQL migration path documented in README.
    """
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("PRAGMA table_info(documents)") as cursor:
            document_columns = {row[1] for row in await cursor.fetchall()}
        if document_columns:
            additions = {
                "tenant_id": "TEXT", "vessel_id": "TEXT", "manufacturer": "TEXT",
                "equipment_model": "TEXT", "page_number": "INTEGER",
                "chunk_index": "INTEGER NOT NULL DEFAULT 0", "document_revision": "TEXT",
                "approval_status": "TEXT NOT NULL DEFAULT 'approved'", "effective_from": "DATE",
                "effective_to": "DATE", "structure_json": "TEXT NOT NULL DEFAULT '{}'",
            }
            for name, definition in additions.items():
                if name not in document_columns:
                    await conn.execute(f"ALTER TABLE documents ADD COLUMN {name} {definition}")

        async with conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='work_orders'") as cursor:
            work_order_sql_row = await cursor.fetchone()
        if work_order_sql_row and "pending_approval" not in (work_order_sql_row[0] or ""):
            await conn.execute("PRAGMA foreign_keys=OFF")
            await conn.execute("ALTER TABLE work_orders RENAME TO work_orders_legacy")
            await conn.execute(
                """CREATE TABLE work_orders (
                    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, vessel_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, equipment_id TEXT NOT NULL,
                    created_by_agent TEXT NOT NULL, justification TEXT NOT NULL,
                    status TEXT CHECK(status IN ('draft','validated','pending_approval','approved','released','execution_reported','verified','closed','rejected')) DEFAULT 'draft',
                    proposal_version INTEGER NOT NULL DEFAULT 1, proposal_hash TEXT NOT NULL DEFAULT '',
                    policy_version TEXT NOT NULL DEFAULT '1', evidence_ids TEXT NOT NULL DEFAULT '[]',
                    approved_by TEXT, approved_at TIMESTAMP, idempotency_key TEXT NOT NULL UNIQUE,
                    version INTEGER NOT NULL DEFAULT 1, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT,
                    FOREIGN KEY (vessel_id) REFERENCES vessels(id) ON DELETE RESTRICT,
                    FOREIGN KEY (thread_id) REFERENCES threads(id) ON DELETE RESTRICT,
                    FOREIGN KEY (equipment_id) REFERENCES equipment(id) ON DELETE RESTRICT
                )"""
            )
            await conn.execute(
                """INSERT INTO work_orders
                   (id,tenant_id,vessel_id,thread_id,turn_id,equipment_id,created_by_agent,justification,status,idempotency_key)
                   SELECT id,tenant_id,vessel_id,thread_id,turn_id,equipment_id,created_by_agent,justification,
                          CASE status WHEN 'pending' THEN 'pending_approval' ELSE status END,
                          'legacy:' || id FROM work_orders_legacy"""
            )
            await conn.execute("DROP TABLE work_orders_legacy")
            await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_thread_turn ON work_orders(thread_id, turn_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_work_orders_equipment ON work_orders(equipment_id)")
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS work_order_events (
                id TEXT PRIMARY KEY, work_order_id TEXT NOT NULL, from_status TEXT,
                to_status TEXT NOT NULL, actor_id TEXT NOT NULL, proposal_version INTEGER NOT NULL,
                policy_version TEXT NOT NULL, evidence_ids TEXT NOT NULL, details TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (work_order_id) REFERENCES work_orders(id) ON DELETE RESTRICT
            )"""
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_work_order_events_order ON work_order_events(work_order_id, timestamp)")
        if document_columns:
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_lookup ON documents(tenant_id, vessel_id, equipment_id, vessel_class, approval_status)")
        await conn.commit()


WORK_ORDER_TRANSITIONS = {
    "draft": {"validated", "rejected"},
    "validated": {"pending_approval", "rejected"},
    "pending_approval": {"approved", "rejected"},
    "approved": {"released", "rejected"},
    "released": {"execution_reported"},
    "execution_reported": {"verified"},
    "verified": {"closed"},
    "closed": set(),
    "rejected": set(),
}


async def transition_work_order(
    work_order_id: str,
    *,
    expected_version: int,
    target_status: str,
    actor_id: str,
    details: dict[str, Any] | None = None,
) -> int:
    """Apply one optimistic, audited lifecycle transition; return the new version."""
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute("SELECT * FROM work_orders WHERE id = ?", (work_order_id,))
        row = await cursor.fetchone()
        if row is None:
            raise ValueError("Work order not found")
        if row["version"] != expected_version:
            raise RuntimeError("Work order version conflict; reload before retrying")
        current = row["status"]
        if target_status not in WORK_ORDER_TRANSITIONS.get(current, set()):
            raise ValueError(f"Invalid work-order transition: {current} -> {target_status}")
        new_version = expected_version + 1
        update = await conn.execute(
            "UPDATE work_orders SET status = ?, version = ? WHERE id = ? AND version = ?",
            (target_status, new_version, work_order_id, expected_version),
        )
        if update.rowcount != 1:
            raise RuntimeError("Work order version conflict; reload before retrying")
        await conn.execute(
            """INSERT INTO work_order_events
               (id, work_order_id, from_status, to_status, actor_id, proposal_version, policy_version, evidence_ids, details)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), work_order_id, current, target_status, actor_id, row["proposal_version"], row["policy_version"], row["evidence_ids"], json.dumps(details or {})),
        )
        await conn.commit()
        return new_version


async def resolve_equipment(vessel_id: str, name_hint: str | None) -> dict[str, Any] | None:
    """Fuzzy-match a crew-language equipment mention to a row in `equipment`.
    Production version: replace the LIKE match with an embedding search over
    equipment.name + known aliases — crew phrasing rarely matches nameplate text."""
    if not name_hint:
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT * FROM equipment
               WHERE vessel_id = ? AND name LIKE ?
               LIMIT 1""",
            (vessel_id, f"%{name_hint}%"),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_crew_profile(engineer_id: str, tenant_id: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM crew_profiles WHERE engineer_id = ? AND tenant_id = ? ORDER BY updated_at DESC LIMIT 1",
            (engineer_id, tenant_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_vessel_equipment(vessel_id: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM equipment WHERE vessel_id = ?", (vessel_id,))
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_equipment_log_history(equipment_id: str, limit: int = 10) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT * FROM equipment_logs WHERE equipment_id = ?
               ORDER BY timestamp DESC LIMIT ?""",
            (equipment_id, limit),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_checklist_for_vessel_class(vessel_class: str, equipment_id: str | None) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if equipment_id:
            cursor = await db.execute(
                "SELECT * FROM checklist_templates WHERE equipment_id = ? OR vessel_class = ?",
                (equipment_id, vessel_class),
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM checklist_templates WHERE vessel_class = ? AND equipment_id IS NULL",
                (vessel_class,),
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def insert_equipment_log(
    log_id: str,
    equipment_id: str,
    thread_id: str,
    engineer_id: str,
    raw_entry: str,
    structured_summary: dict[str, Any],
    log_type: str,
    confidence: float,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO equipment_logs
               (id, equipment_id, thread_id, engineer_id, raw_entry,
                structured_summary, log_type, extraction_confidence)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                log_id,
                equipment_id,
                thread_id,
                engineer_id,
                raw_entry,
                json.dumps(structured_summary),
                log_type,
                confidence,
            ),
        )
        await db.commit()


async def insert_atex_event(
    event_id: str,
    tenant_id: str,
    vessel_id: str,
    equipment_id: str,
    thread_id: str,
    zone_class: str,
    trigger_reading: dict[str, Any],
    severity: str,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO atex_hazard_events
               (id, tenant_id, vessel_id, equipment_id, thread_id, zone_class,
                trigger_reading, severity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event_id,
                tenant_id,
                vessel_id,
                equipment_id,
                thread_id,
                zone_class,
                json.dumps(trigger_reading),
                severity,
            ),
        )
        await db.commit()


async def search_documents(
    vessel_class: str,
    equipment_id: str | None,
    query: str,
    *,
    tenant_id: str | None = None,
    vessel_id: str | None = None,
    equipment: dict[str, Any] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Hybrid RAG search using BM25Okapi, HNSW dense lookup, and reciprocal-rank fusion.

    Metadata filters are hard constraints. Exact identifier boosts supplement BM25.
    HNSW is optional at runtime; when its native package is unavailable or the index
    cannot be built, dense results use exact cosine scoring. No learned reranker runs.
    """
    # Keep identifiers intact for exact matching; normalize other terms for BM25-like ranking.
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", query.lower())
    synonym_map = {
        "fluctuating": {"unstable", "varying", "oscillating"},
        "unstable": {"fluctuating", "varying", "oscillating"},
        "dropping": {"falling", "decreasing", "low"},
        "overheating": {"high temperature", "hot", "temperature"},
    }
    words = [w for w in tokens if len(w) > 2]
    # Search expansion is additive and never rewrites equipment identifiers or the user query.
    expanded_words = words + [alias for word in tokens for alias in synonym_map.get(word, set())]
    query_terms = _search_tokens(" ".join(expanded_words))
    exact_terms = {w for w in tokens if any(c.isdigit() for c in w) or "-" in w or "/" in w}

    # Semantic setup (if API key available, else skip semantic)
    query_embedding = None
    if os.environ.get("OPENAI_API_KEY") and os.environ.get("OPENAI_API_KEY") != "sk-dummy-for-import-only":
        try:
            from langchain_openai import OpenAIEmbeddings

            embedder = OpenAIEmbeddings(model="text-embedding-3-small")
            query_embedding = embedder.embed_query(query)
        except Exception:
            pass

    def cosine_similarity(v1, v2):
        if not v1 or not v2 or len(v1) != len(v2):
            return 0.0
        dot = sum(a * b for a, b in zip(v1, v2))
        norm1 = sum(a * a for a in v1) ** 0.5
        norm2 = sum(b * b for b in v2) ** 0.5
        if norm1 == 0 or norm2 == 0:
            return 0.0
        return dot / (norm1 * norm2)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # Tenant and vessel scope are hard filters. Generic approved documents may be
        # shared, while equipment-bound documents must match the resolved equipment.
        clauses = ["approval_status = 'approved'", "(effective_from IS NULL OR effective_from <= date('now'))",
                   "(effective_to IS NULL OR effective_to >= date('now'))"]
        params: list[Any] = []
        if tenant_id:
            clauses.append("(tenant_id IS NULL OR tenant_id = ?)")
            params.append(tenant_id)
        if vessel_id:
            clauses.append("(vessel_id IS NULL OR vessel_id = ?)")
            params.append(vessel_id)
        if equipment_id:
            clauses.append("(equipment_id IS NULL OR equipment_id = ?)")
            params.append(equipment_id)
        else:
            clauses.append("equipment_id IS NULL")
        if vessel_class:
            clauses.append("(vessel_class IS NULL OR vessel_class = ?)")
            params.append(vessel_class)
        cursor = await db.execute("SELECT * FROM documents WHERE " + " AND ".join(clauses), params)
        rows = await cursor.fetchall()
        candidates = [dict(r) for r in rows]
        for candidate in candidates:
            try:
                candidate["structure_json"] = json.loads(candidate.get("structure_json") or "{}")
            except (TypeError, ValueError):
                candidate["structure_json"] = {}

        lexical_ranked: list[tuple[float, dict[str, Any]]] = []
        semantic_ranked: list[tuple[float, dict[str, Any]]] = []
        tokenized_corpus: list[list[str]] = []
        for cand in candidates:
            text = " ".join(str(cand.get(k) or "") for k in (
                "title", "content", "section_name", "manufacturer", "equipment_model"
            )).lower()
            tokenized_corpus.append(_search_tokens(text))

        if candidates and query_terms:
            bm25 = BM25Okapi(tokenized_corpus)
            bm25_scores = bm25.get_scores(query_terms)
            for score, doc_tokens, cand in zip(bm25_scores, tokenized_corpus, candidates):
                lexical_score = float(score) + sum(3.0 for identifier in exact_terms if identifier in doc_tokens)
                if any(term in doc_tokens for term in query_terms):
                    lexical_ranked.append((lexical_score, cand))

        if query_embedding and candidates:
            candidate_ids = {cand["id"] for cand in candidates}
            dense_index, label_to_id = await _get_dense_index(db)
            if dense_index is not None:
                try:
                    import numpy as np

                    wanted = min(len(label_to_id), len(candidate_ids))
                    matches = dense_index.search(
                        np.asarray(query_embedding, dtype=np.float32),
                        max(1, wanted),
                        predicate=lambda label: label_to_id.get(int(label)) in candidate_ids,
                    )
                    by_id = {cand["id"]: cand for cand in candidates}
                    for label, _distance in matches[0]:
                        cand = by_id.get(label_to_id.get(int(label)))
                        try:
                            semantic_score = cosine_similarity(query_embedding, json.loads(cand["embedding"])) if cand else 0.0
                        except (TypeError, ValueError, json.JSONDecodeError):
                            semantic_score = 0.0
                        if cand is not None and semantic_score > 0:
                            semantic_ranked.append((semantic_score, cand))
                except Exception:
                    semantic_ranked.clear()

            if not semantic_ranked:
                # Exact fallback also covers HNSW filter/API errors and small empty indexes.
                for cand in candidates:
                    if not cand.get("embedding"):
                        continue
                    try:
                        doc_embedding = json.loads(cand["embedding"])
                        semantic_score = cosine_similarity(query_embedding, doc_embedding)
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
                    if semantic_score > 0:
                        semantic_ranked.append((semantic_score, cand))

        lexical_ranked.sort(key=lambda x: x[0], reverse=True)
        semantic_ranked.sort(key=lambda x: x[0], reverse=True)
        # Reciprocal rank fusion keeps lexical and dense search scores comparable.
        fused: dict[str, tuple[float, dict[str, Any]]] = {}
        for ranked in (lexical_ranked, semantic_ranked):
            for rank, (_, cand) in enumerate(ranked, start=1):
                key = cand["id"]
                prior = fused.get(key, (0.0, cand))[0]
                fused[key] = (prior + 1.0 / (60 + rank), cand)
        ranked_docs = sorted(fused.values(), key=lambda item: item[0], reverse=True)
        # Do not fall back to arbitrary candidates when there is no retrieval evidence.
        results = []
        for score, cand in ranked_docs:
            if score < (1.0 / 61.0):
                continue
            if equipment:
                if cand.get("manufacturer") and equipment.get("manufacturer") and cand["manufacturer"].casefold() != equipment["manufacturer"].casefold():
                    continue
                model = cand.get("equipment_model")
                if model and equipment.get("model") and model.casefold() != equipment["model"].casefold():
                    continue
            cand["retrieval_score"] = score
            cand["provenance"] = {
                "document_id": cand["id"], "revision": cand.get("document_revision"),
                "page": cand.get("page_number"), "section": cand.get("section_name"),
                "approval_status": cand.get("approval_status"),
            }
            results.append(cand)
            if len(results) >= limit:
                break
        return results


async def update_crew_profile(
    engineer_id: str,
    tenant_id: str,
    vessel_class: str | None = None,
    equipment_model: str | None = None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM crew_profiles WHERE engineer_id = ? AND tenant_id = ?", (engineer_id, tenant_id)
        )
        row = await cursor.fetchone()
        if row:
            profile = dict(row)
            known_classes = json.loads(profile["known_vessel_classes"])
            known_models = json.loads(profile["known_equipment_models"] or "[]")

            updated = False
            if vessel_class and vessel_class not in known_classes:
                known_classes.append(vessel_class)
                updated = True
            if equipment_model and equipment_model not in known_models:
                known_models.append(equipment_model)
                updated = True

            if updated:
                await db.execute(
                    "UPDATE crew_profiles SET known_vessel_classes = ?, known_equipment_models = ?, updated_at = CURRENT_TIMESTAMP WHERE engineer_id = ? AND tenant_id = ?",
                    (json.dumps(known_classes), json.dumps(known_models), engineer_id, tenant_id),
                )
        else:
            known_classes = [vessel_class] if vessel_class else []
            known_models = [equipment_model] if equipment_model else []
            await db.execute(
                "INSERT INTO crew_profiles (id, engineer_id, tenant_id, known_vessel_classes, known_equipment_models) VALUES (?, ?, ?, ?, ?)",
                (
                    f"crew-profile-{engineer_id}",
                    engineer_id,
                    tenant_id,
                    json.dumps(known_classes),
                    json.dumps(known_models),
                ),
            )
        await db.commit()


async def insert_message(message_id: str, thread_id: str, role: str, content: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO messages (id, thread_id, role, content) VALUES (?, ?, ?, ?)",
            (message_id, thread_id, role, content),
        )
        await db.commit()


async def get_thread_messages(thread_id: str, limit: int = 10) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM messages WHERE thread_id = ? ORDER BY timestamp DESC LIMIT ?",
            (thread_id, limit),
        )
        rows = await cursor.fetchall()
        res = [dict(r) for r in rows]
        res.reverse()
        return res
