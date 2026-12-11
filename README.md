# Vigilix — Evidence-First Video Incident Agent

**Track:** Web2 — Agentic AI & Automation (TrueForge)

Vigilix is an evidence-first video incident response agent built for the Code Relay 5.0 hackathon. It pairs a **FastMCP** tool server with a **SQLite (WAL mode)** state machine and a **hash-bound Propose → Commit Authorization Gateway** so that AI agents can search and verify video evidence autonomously while never executing irreversible actions (like filing incident tickets) without explicit human approval.

## Architecture

1. **FastMCP Server (`server.py`)**: Exposes investigation tools (`search_moments`, `verify_and_redact`, `propose_ticket`, and `commit_ticket`) over SSE (`http://127.0.0.1:8000/sse`) for TrueForge integration, with `commit_ticket` marked `destructiveHint: True`.
2. **Propose → Commit Authorization Gateway (`gateway.py`)**:
   - `propose_action`: Canonicalizes action arguments, computes a SHA-256 `args_hash`, and persists a `PROPOSED` draft in SQLite with a deterministic `idempotency_key`.
   - `commit_action`: Verifies that the draft exists, is in `PROPOSED` state, and that both `submitted_args_hash` and `explicit_args` match the stored SHA-256 digest before atomically creating the ticket and marking the draft `EXECUTED`.
3. **SQLite WAL State Machine (`database.py` & `schemas.py`)**: Enforces strict Pydantic v2 schemas (`CandidateWindow`, `VerifyResponse`, `DraftResponse`, `CommitResponse`) and ACID persistence across `jobs`, `drafts`, and `tickets` tables with `UNIQUE` idempotency keys.
4. **Agent Playbook (`skills/SKILL.md` & `trueforge_config.json`)**: Enforces evidence-first investigation rules, corrupt-stream fallback handling, and strict Propose → Commit sequencing.

## How to Run

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Initialize the database and start the FastMCP SSE server:
   ```bash
   python run_demo.py
   ```
3. Connect TrueForge to:
   ```text
   http://127.0.0.1:8000/sse
   ```
   (Configuration is provided in `trueforge_config.json`.)

## Security

Vigilix uses a **hash-bound approval gate** (`AuthorizationGateway`):
- Irreversible actions (`commit_ticket`) are flagged for human approval in both FastMCP (`destructiveHint: True`) and `trueforge_config.json` (`require_approval_for_tools`).
- Any mismatch between the approved `args_hash`, `explicit_args`, and the stored canonical draft hash triggers a `SECURITY ALERT` and blocks execution.
- Database-level `UNIQUE` idempotency keys prevent duplicate ticket creation on retries.
