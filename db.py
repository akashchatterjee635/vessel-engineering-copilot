"""Thin async data-access layer. Kept separate from graph.py so the
orchestration logic isn't tangled with SQL, and so these functions are
independently testable/mockable."""

import json
import os
import re
import uuid
from typing import Any

import aiosqlite

DB_PATH = os.environ.get("VESSEL_COPILOT_DB", "vessel_copilot.db")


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
    """
    Hybrid RAG Search:
    1. Hard metadata filtering by applicability and approval status.
    2. Local BM25-style lexical term scoring with exact-identifier boosts.
    3. Optional dense cosine scoring from OpenAI query/document embeddings.
    4. Reciprocal rank fusion of the lexical and dense result lists.

    This is application-level scoring, not a call to a dedicated BM25 engine. No
    learned or cross-encoder reranker is applied after fusion.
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
    words.extend(alias for word in tokens for alias in synonym_map.get(word, set()))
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
        if not v1 or not v2:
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
        avg_len = max(
            sum(len(re.findall(r"\w+", str(c.get("content") or ""))) for c in candidates) // max(len(candidates), 1),
            1,
        )
        for cand in candidates:
            text = " ".join(str(cand.get(k) or "") for k in (
                "title", "content", "section_name", "manufacturer", "equipment_model"
            )).lower()
            text_tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", text)
            # BM25-style term weighting with document-length normalization.
            doc_len = max(len(text_tokens), 1)
            lexical_score = 0.0
            for word in set(words):
                tf = text_tokens.count(word)
                if tf:
                    lexical_score += (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * doc_len / avg_len))
            for identifier in exact_terms:
                if identifier in text:
                    lexical_score += 3.0
            if lexical_score > 0:
                lexical_ranked.append((lexical_score, cand))

            semantic_score = 0.0
            if query_embedding and cand.get("embedding"):
                try:
                    doc_embedding = json.loads(cand["embedding"])
                    semantic_score = cosine_similarity(query_embedding, doc_embedding)
                except Exception:
                    pass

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
