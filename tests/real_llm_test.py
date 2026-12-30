"""
Real-LLM smoke test — uses the actual OpenAI API with GPT-6 Luna by default.

Runs the seven project workflow scenarios against the configured model. Telemetry and
external vessel-service tools use local deterministic mocks; GPT handles triage and
the workflow-specific language tasks.

Usage:
    python tests/real_llm_test.py
"""

import asyncio
import os
import re
import sys
import uuid


# Load .env before importing graph (which inits ChatOpenAI at import time)
def load_dotenv(path=".env"):
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, val = line.partition("=")
                    os.environ.setdefault(key.strip(), val.strip())


# Make sure the project root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Load .env from project root
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

# Verify API key is set
api_key = os.environ.get("OPENAI_API_KEY", "")
if not api_key or api_key.startswith("sk-..."):
    print("ERROR: OPENAI_API_KEY not set or is placeholder. Check your .env file.")
    sys.exit(1)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Set test DB path and model
os.environ["VESSEL_COPILOT_DB"] = os.path.join(ROOT, "test_vessel_copilot.db")
os.environ["VESSEL_COPILOT_CHECKPOINTS_DB"] = os.path.join(ROOT, "test_vessel_checkpoints_real.db")
os.environ["MODEL_CONFIG_PATH"] = os.path.join(ROOT, "mlops", "model_config.yaml")
os.environ["CEMG_SQLITE_PATH"] = os.path.join(ROOT, "cemg_memory.db")
os.environ["MCP_SERVERS_ENABLED"] = "false"
model = os.environ.get("VESSEL_COPILOT_MODEL", "gpt-6-luna")
if model.startswith("gpt-6"):
    os.environ.setdefault("VESSEL_COPILOT_TEMPERATURE", "1")

print(f"Using model: {model}")
print("API key: configured (value hidden)")
print()

# Initialize CEMG database tables before importing graph
# (seed.py deletes cemg_memory.db, and SqliteStorage doesn't auto-create on __init__)
try:
    from cemg.storage import SqliteStorage as _CemgStorage

    _cs = _CemgStorage(db_path=os.environ["CEMG_SQLITE_PATH"])
    _cs._init_db()
    print("CEMG database initialized.")
except Exception as e:
    print(f"CEMG init skipped (fallback will be used): {e}")

import graph as g

COMMON_STATE = {
    "tenant_id": "tenant-001",
    "vessel_id": "vessel-001",
    "vessel_class": "Aframax",
    "engineer_id": "engineer-001",
    "user_role": "chief_engineer",
}


async def run_scenario(name: str, query: str, expected_interaction: str):
    print(f"{'=' * 60}")
    print(f"REAL LLM TEST: {name}")
    print(f"Query: {query[:80]}")
    print(f"{'=' * 60}")

    thread_id = str(uuid.uuid4())
    cfg = {"configurable": {"thread_id": thread_id}}
    state = {**COMMON_STATE, "thread_id": thread_id, "user_query": query}

    try:
        result = await g.app.ainvoke(state, config=cfg)
        graph_state = await g.app.aget_state(cfg)
        if graph_state.next and "ActionAgent" in graph_state.next:
            approval = g.build_approval_binding(graph_state.values, COMMON_STATE["engineer_id"])
            await g.app.aupdate_state(
                cfg,
                {
                    "triage_decision": {**graph_state.values["triage_decision"], "human_approval": "approved"},
                    "approval_record": approval,
                },
            )
            result = await g.app.ainvoke(None, config=cfg)
    except Exception as exc:
        safe_error = re.sub(r"sk-[A-Za-z0-9_-]+", "[redacted]", str(exc))
        print(f"Scenario result   : FAIL ({type(exc).__name__}: {safe_error[:240]})")
        return False, None
    result = result or {}

    synthesis = result.get("final_synthesis", {})
    triage = result.get("triage_decision", {})
    audit_count = len(result.get("audit_records", []))

    print(f"Interaction type : {triage.get('interaction_type', 'N/A')}")
    expected_result = {
        "diagnostic": "final_synthesis",
        "logbook_entry": "logbook_result",
        "onboarding_check": "onboarding_result",
        "checklist_request": "checklist_result",
        "port_assistance": "port_assistance_state",
    }.get(expected_interaction)
    clarification = bool(triage.get("requires_clarification")) or bool(result.get("clarification_question"))
    passed = (
        triage.get("interaction_type") == expected_interaction
        and bool(result.get(expected_result))
        and not clarification
    )
    print(f"Expected route    : {expected_interaction}")
    print(f"Confidence        : {triage.get('confidence', 'N/A')}")
    print(f"Clarification     : {clarification}")
    print(f"Scenario result   : {'PASS' if passed else 'FAIL'}")
    print(f"Urgency          : {triage.get('urgency', 'N/A')}")
    print(f"Reasoning        : {triage.get('reasoning', 'N/A')[:120]}")
    print()
    print("--- Synthesis ---")
    print(synthesis.get("evaluation", "No synthesis")[:500])
    print()
    print(f"Audit records    : {audit_count}")
    print()
    return passed, result


async def main():
    # Seed the DB first
    print("Seeding test database...")
    import seed

    seed.seed()

    # Initialize CEMG database tables after seed.py deletes them
    try:
        from cemg.storage import SqliteStorage as _CemgStorage

        _cs = _CemgStorage(db_path=os.environ["CEMG_SQLITE_PATH"])
        _cs._init_db()
        print("CEMG database initialized (post-seed).")
    except Exception as e:
        print(f"CEMG init skipped (fallback will be used): {e}")

    print()

    results = []
    scenarios = [
        ("Diagnostic query on ordinary equipment", "The aux boiler feed pump is making a grinding noise on startup", "diagnostic"),
        ("Logbook entry", "Tightened the gland packing on the aux boiler feed pump; noise reduced and no further action was needed.", "logbook_entry"),
        ("Onboarding compatibility check", "I just got assigned to this vessel. What is different from what I am used to?", "onboarding_check"),
        ("Checklist request", "Can I get today's engine room rounds checklist?", "checklist_request"),
        ("ATEX Zone 1 equipment diagnostic", "Cargo pump #1 seems to be running hotter than usual", "diagnostic"),
        ("Port assistance after docking", "We are docked at Rotterdam. What weather is expected, and which nearby suppliers service spare parts?", "port_assistance"),
    ]
    for name, query, expected in scenarios:
        results.append(await run_scenario(name, query, expected))

    original_run_telemetry = g.run_telemetry

    async def critical_telemetry(tenant_id, vessel_id, equipment_id):
        from datetime import datetime, timezone

        return {
            "tenant_id": tenant_id,
            "vessel_id": vessel_id,
            "equipment_id": equipment_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "valid",
            "sensor_fault": False,
            "stuck_sensor": False,
            "gas_reading_pct_lel": 25.0,
            "units": {"gas_reading_pct_lel": "%LEL"},
            "valid_ranges": {"gas_reading_pct_lel": [0.0, 100.0]},
        }

    g.run_telemetry = critical_telemetry
    try:
        hot_result = await run_scenario(
            "ATEX critical gas reading",
            "Cargo pump #1 has a 25% LEL gas reading in its Zone 1 area. What immediate response is required?",
            "diagnostic",
        )
        results.append(hot_result)
        critical_alert = ((hot_result[1] or {}).get("atex_alert") or {}).get("severity") == "critical"
        import sqlite3

        conn = sqlite3.connect(os.environ["VESSEL_COPILOT_DB"])
        event_count = conn.execute("SELECT COUNT(*) FROM atex_hazard_events").fetchone()[0]
        conn.close()
        hazard_path = critical_alert and event_count > 0
        print(f"Critical ATEX event: {'PASS' if hazard_path else 'FAIL'} (events={event_count})")
        results[-1] = (hot_result[0] and hazard_path, hot_result[1])
    finally:
        g.run_telemetry = original_run_telemetry

    passed_count = sum(1 for passed, _ in results if passed)
    print(f"\nScenario summary: {passed_count}/{len(results)} passed")

    # Print final audit report
    print("=" * 60)
    print("AUDIT REPORT")
    print("=" * 60)
    import sqlite3

    db_path = os.path.join(ROOT, "test_vessel_copilot.db")
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT agent_name, tool_name, prompt_tokens, completion_tokens, estimated_cost FROM tool_call_audit ORDER BY rowid DESC LIMIT 20"
    ).fetchall()
    total_cost = conn.execute("SELECT SUM(estimated_cost) FROM tool_call_audit").fetchone()[0] or 0
    total_tokens = (
        conn.execute("SELECT SUM(prompt_tokens)+SUM(completion_tokens) FROM tool_call_audit").fetchone()[0] or 0
    )
    conn.close()

    print(f"{'Agent':<30} {'Tool':<20} {'P.Tok':>6} {'C.Tok':>6} {'Cost':>8}")
    print("-" * 76)
    for agent, tool, p, c, cost in rows:
        if tool == "openai_llm":
            print(f"{(agent or ''):<30} {(tool or ''):<20} {(p or 0):>6} {(c or 0):>6} ${(cost or 0):>7.5f}")
    print("-" * 76)
    print(f"{'TOTAL':<52} {total_tokens:>6} tokens   ${total_cost:.5f}")
    print()
    if passed_count != len(results):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
