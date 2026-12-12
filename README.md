<div align="center">

# Vigilix: Evidence-First Video Incident Agent

**AI proposes. Deterministic tools verify. Humans authorize.**

![Code Relay 5.0](https://img.shields.io/badge/Code%20Relay-5.0-blue)
![Track](https://img.shields.io/badge/Track-Agentic%20AI%20%26%20Automation-purple)
![Agent harness](https://img.shields.io/badge/Harness-TrueForge-orange)
![Tools](https://img.shields.io/badge/Tools-FastMCP-green)
![Data](https://img.shields.io/badge/Data-Synthetic%20only-lightgrey)

</div>

Vigilix (engine: SightClip) turns a warehouse safety incident query into a verified, privacy-redacted incident brief. It searches multi-camera archives, proves the exact evidence with FFmpeg and OpenCV in an isolated sandbox, and then stops: no ticket, alert, or export happens until a human clicks **Allow** on the exact call.

---

## The Problem

After a safety incident, someone has to dig through fragmented CCTV archives.

- **Slow.** In a 2026 vendor survey by [Coram](https://www.coram.ai/post/the-incidents-you-never-investigate), 46.5% of respondents said finding the right footage takes more than 30 minutes. *(It is a vendor survey, so read it as directional.)*
- **Error-prone.** Long manual reviews miss brief events.
- **Privacy risk.** Sharing raw footage exposes people who never consented to appear in an incident file.
- **Untrustworthy shortcuts.** Generic video LLMs can state a timestamp that was never verified, and they should not be allowed to file tickets or send alerts on their own.

Vigilix is built around one rule: **the model never writes a timestamp, and it never performs a consequential action without human approval.**

---

## System Architecture

```mermaid
flowchart LR
  classDef human fill:#fff3cd,stroke:#b8860b,color:#000000
  classDef agent fill:#e3f2fd,stroke:#1565c0,color:#000000
  classDef server fill:#e8f5e9,stroke:#2e7d32,color:#000000
  classDef store fill:#f3e5f5,stroke:#6a1b9a,color:#000000
  classDef sandbox fill:#ffebee,stroke:#c62828,color:#000000

  H(["Human operator"]):::human

  subgraph TF["TrueForge Agent Harness"]
    direction TB
    Root["Root agent"]:::agent
    Scout["Scout sub-agent"]:::agent
    Verifier["Verifier sub-agent"]:::agent
    Policy["Policy Reviewer sub-agent"]:::agent
    Root --> Scout
    Root --> Verifier
    Root --> Policy
  end

  GATE{{"Human Approval Gate<br/>Allow or Deny, once per call"}}:::human

  subgraph MCP["FastMCP Server - Video-Infra tools"]
    direction TB
    Tools["search, stage, verify, propose, commit"]:::server
    Gateway["Authorization Gateway<br/>draft + args hash + idempotency key"]:::server
    Tools --- Gateway
  end

  DB[("SQLite - WAL mode<br/>index, SOPs, memory, jobs, drafts, audit")]:::store

  subgraph SB["Daytona Sandbox - no outbound network"]
    direction TB
    FF["ffprobe + ffmpeg<br/>integrity and exact frames"]:::sandbox
    CV["OpenCV<br/>redaction + QA pass"]:::sandbox
    FF --> CV
  end

  H -->|"incident query"| TF
  TF -->|"MCP tool calls"| MCP
  MCP <-->|"state, drafts, audit log"| DB
  MCP -->|"15-30 s clip, sha256"| SB
  SB -->|"JSON evidence + redacted derivative"| MCP
  TF -.->|"commit tools only"| GATE
  GATE -.->|"decision"| TF
  GATE --- H
```

| Layer | What it does | Why it is separate |
| :--- | :--- | :--- |
| **TrueForge** | Runs the agent loop, sub-agents, and the approval pause | Keeps reasoning and consent in one auditable place |
| **FastMCP server** | The only door to archive, sandbox, SOPs, drafts, and tickets | Capabilities that do not exist as tools cannot be abused |
| **SQLite (WAL)** | State, drafts, idempotency ledger, memory, audit log | Crash-safe, local, inspectable |
| **Daytona sandbox** | Decodes untrusted media with fixed scripts and no network | Contains bad files and blocks exfiltration |

---

## Agent Workflow

```mermaid
sequenceDiagram
  autonumber
  actor Op as Operator
  participant Scout as Scout
  participant Ver as Verifier
  participant SB as Sandbox
  participant Pol as Policy Reviewer
  participant MCP as MCP Server
  participant Gate as Approval Gate

  Op->>Scout: Forklift near-miss, Dock 2, around 14:05
  Scout->>MCP: search_moments
  MCP-->>Scout: up to 3 candidate windows (IDs and scores)
  Scout->>Ver: candidate windows
  Ver->>MCP: stage_clip_to_sandbox
  MCP->>SB: upload slice with sha256
  Ver->>MCP: verify_and_redact
  MCP->>SB: ffprobe, ffmpeg, OpenCV, QA
  SB-->>MCP: PTS, hashes, decode status, QA status
  MCP-->>Ver: typed JSON evidence
  Ver->>Pol: verified evidence only
  Pol->>MCP: get_sop and prior approved cases
  MCP-->>Pol: SOP version and advisory memory
  Pol-->>Op: applicable rules and conflicts
  Pol->>MCP: propose_ticket
  MCP-->>Pol: draft_id and args_hash
  Pol->>Gate: commit_ticket with exact arguments
  Gate->>Op: pause and show exact call
  Op-->>Gate: Allow or Deny
  Gate->>MCP: execute approved call
  MCP-->>Op: ticket ID and incident brief
```

**Six steps:** Scout → Verifier (FFmpeg and OpenCV) → Policy Reviewer → Propose Ticket → Human Approval → Commit Ticket and Report.

### Failure Drill

```mermaid
flowchart TD
  classDef bad fill:#ffebee,stroke:#c62828,color:#000000
  classDef fix fill:#e8f5e9,stroke:#2e7d32,color:#000000
  classDef human fill:#fff3cd,stroke:#b8860b,color:#000000

  A["Corrupt or unreadable video"]:::bad --> A2["ffprobe or ffmpeg error recorded"]:::fix
  A2 --> A3["Retry alternate camera under same job ID<br/>lower confidence"]:::fix
  A3 --> R["Brief flags the failed asset"]:::human

  B["Low confidence or no match"]:::bad --> B2["Bounded re-search in authorized scope"]:::fix
  B2 --> B3["INCONCLUSIVE and no ticket drafted"]:::fix
  B3 --> R

  C["Redaction QA flags a frame"]:::bad --> C2["Export blocked, original preserved"]:::fix
  C2 --> C3["Contact sheet sent to human review"]:::human
  C3 --> R

  D["Missing audio"]:::bad --> D2["Continue visual-only<br/>transcript marked unavailable"]:::fix
  D2 --> R
```

---

## The "Propose → Commit" Security Gateway

Consequential actions never run in one step.

```mermaid
sequenceDiagram
  autonumber
  participant Agent as Agent
  participant TF as TrueForge
  participant Human as Human
  participant MCP as MCP Server
  participant DB as SQLite

  Agent->>MCP: propose_ticket(args)
  MCP->>DB: save immutable draft, args_hash, idempotency_key
  MCP-->>Agent: draft_id and preview
  Agent->>TF: commit_ticket(draft_id, args, args_hash)
  TF->>Human: pause and show tool name with exact arguments
  Human-->>TF: Allow
  TF->>MCP: execute approved call
  MCP->>DB: load draft, recompute hash, check status
  alt hash matches and draft not yet executed
    MCP->>DB: write intent, execute, mark EXECUTED
    MCP-->>Agent: ticket_id
  else arguments differ or already executed
    MCP-->>Agent: blocked, or existing result returned
  end
```

1. **Propose.** The agent submits a draft. The server stores it as immutable, with a SHA-256 hash of the canonical arguments and an idempotency key.
2. **Human approval.** TrueForge pauses on the commit call and shows the exact tool and arguments. A human must click **Allow** (and local operator approval is recorded via `gateway.py`). Approval is per call, not per session or time window.
3. **Commit.** The MCP server recomputes the hash and compares it with the stored draft. If the arguments differ from what was proposed, or the draft was already executed, the action is blocked.

### Why the agent cannot go around it
- There is no raw-export tool and no raw-delete tool. They do not exist in the MCP server.
- Every side-effecting tool is either behind the gate or enforced server-side. The server checks preconditions itself and does not rely on the model's good behaviour.
- Export is bound to the SHA-256 of the QA-checked redacted derivative.
- The sandbox runs fixed scripts with no outbound network, so a generic code tool cannot send data out.

---

## The 6 Code Relay Patterns Used

| Pattern | In Vigilix | Fails without it |
| :--- | :--- | :--- |
| **Human Approval** | The gateway gates `commit_ticket` (and external actions) once per call | Unauthorized tickets, alerts, and exports |
| **Sub-Agents** | Scout searches, Verifier proves evidence, Policy Reviewer sees only clean verified JSON | One context drowns in candidates, frame logs, and SOPs |
| **Memory** | Local SQLite stores calibrated camera offsets, SOP versions, and approved case summaries (advisory only; never suppresses a new alert) | Camera corrections and prior rulings are lost |
| **Context Management** | Agents exchange JSON references (`asset_id`, path, hash, status), never raw video frames | Frame dumps overflow the context window |
| **Tool Use (FastMCP)** | A Python FastMCP server exposes typed archive, media, SOP, and gateway tools | No grounded access to the archive or sandbox |
| **Long-run Execution** | A SQLite state machine with checkpoints, leases, and idempotency keys | A crash restarts the job or duplicates a ticket |

*(Sandboxed execution via Daytona is an architecture component, not one of the six patterns.)*

```mermaid
stateDiagram-v2
  [*] --> QUEUED
  QUEUED --> SCOUTING
  SCOUTING --> VERIFYING
  SCOUTING --> INCONCLUSIVE : no match
  VERIFYING --> REVIEWING_POLICY
  VERIFYING --> BLOCKED_REDACTION : QA flagged a frame
  VERIFYING --> FAILED : unrecoverable error
  REVIEWING_POLICY --> DRAFTING
  DRAFTING --> WAITING_APPROVAL
  WAITING_APPROVAL --> COMMITTING : Allow
  WAITING_APPROVAL --> DENIED : Deny
  COMMITTING --> COMPLETED
  COMPLETED --> [*]
  INCONCLUSIVE --> [*]
  BLOCKED_REDACTION --> [*]
  FAILED --> [*]
  DENIED --> [*]
```

If the process crashes during `WAITING_APPROVAL`, the job reloads from SQLite. If the draft already executed, the existing ticket is reported. Otherwise a fresh human approval is required. It never auto-executes.

---

## Tech Stack

- **Agent Orchestration:** TrueForge
- **Backend / Tools:** Python 3.10+, FastMCP
- **Database:** SQLite (WAL Mode)
- **Video Processing:** FFmpeg, OpenCV, Daytona Sandbox
- **Models:** Local Ollama (`qwen3-vl:4b`) with Gemini (`gemini-2.5-flash`) as an optional fast runner (synthetic data only)
- **Data:** 100% synthetic warehouse footage. No real CCTV, no real people.

---

## Quick Start

**Prerequisites:** Python 3.10+, Node.js (for TrueForge), FFmpeg / `ffprobe` on `PATH`, and optionally Ollama. Copy `.env.example` to `.env` and add your own keys. Never commit `.env`.

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Start the Video-Infra MCP server (SSE on port 8000, or --transport streamable-http)
python run_demo.py

# 3. In a second terminal, run TrueForge
npx @truefoundry/trueforge@latest
```

In the TrueForge UI, connect an MCP server at `http://127.0.0.1:8000/sse` (or `http://127.0.0.1:8000/mcp` for Streamable HTTP, as configured in `trueforge_config.json`).

Ask: *"Forklift near-miss, Dock 2, around 14:05."*

---

## Repository Structure

```text
vigilix/
├── README.md
├── requirements.txt
├── pytest.ini                   # pytest configuration (pythonpath = .)
├── .gitignore
├── .env.example                 # placeholders only, no real keys
├── trueforge_config.json        # TrueForge MCP connector & approval config
├── run_demo.py                  # starts the FastMCP server
├── src/
│   ├── __init__.py
│   ├── server.py                # FastMCP Video-Infra server and tool definitions
│   ├── schemas.py               # strict Pydantic v2 models
│   ├── database.py              # SQLite (WAL mode) schema & transaction helpers
│   ├── gateway.py               # propose -> commit authorization gateway & idempotency ledger
│   ├── video_index.py           # FFmpeg/ffprobe-backed video indexing & Scout search
│   └── policy_review.py         # SOP evaluation, advisory memory & incident brief renderer
├── sandbox/                     # Daytona runner, job staging, ffprobe/ffmpeg/OpenCV worker
├── skills/                      # SKILL.md & vigilix-incident-audit playbook
├── sops/                        # versioned facility SOPs loaded into SQLite
└── tests/                       # conftest.py + gateway, Scout, Verifier, and Policy Review tests
```

---

## Project Status

| Capability | Status |
| :--- | :--- |
| FastMCP server with search and verification tools | Done |
| Propose → commit gateway with hash check and idempotency | Done |
| SQLite state machine and checkpoint resume | Done |
| Sandbox pipeline (`ffprobe`, `ffmpeg`, OpenCV) | Done |
| Redaction plus asymmetric QA pass | Done |
| Live approval in the TrueForge UI | In Progress |

---

## Limitations and Honest Boundaries

- **Probabilistic parts remain.** Search ranking and the vision model's interpretation are probabilistic. Only timestamps, hashes, integrity checks, and extraction are deterministic. The report keeps these signals separate.
- **Redaction reduces risk, it does not guarantee anonymization.** A second, different detector flags misses and any uncertain frame blocks export. Plate redaction is best-effort.
- **Prompt injection is mitigated, not eliminated.** Defenses are capability minimization (no raw-export tool), a quarantined vision call with structured output, gated actions, and a no-network sandbox. A hostile sign could still bias a verdict, so humans approve from structured arguments.
- **Synthetic data only.** Results on synthetic footage show the workflow works. They do not prove accuracy on real cameras.
- **Privacy posture.** Privacy-by-design: redacted derivatives and access logs. This is not a legal compliance claim.
- **Mock side effects.** Tickets and alerts go to a local adapter in this prototype. There is no live VMS integration.

---

## Demo

- **Demo Video:** [Paste your YouTube/Drive link here]
- **Team:** Sibam (Integration & Gateway), Pritam (Video Pipeline), Tanmay (Pitch), Suryansh (UI/UX)

---

## License

MIT License
