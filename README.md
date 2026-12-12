# Vigilix

Vigilix is an evidence-first incident investigation agent for the Code Relay 5.0 TrueForge track. SightClip implements Scout retrieval and Verifier processing for synthetic and open-source video. The Policy Reviewer applies a versioned warehouse SOP to observations from a reviewed derivative.

## Architecture

- `server.py` exposes read-only search and metadata tools and two write tools for staging and verification. Both write tools declare `readOnlyHint=False` and `destructiveHint=False`. Ticket execution remains gated.
- `video_index.py` indexes operator-labeled windows from local video. A fixed `ffprobe` command reads frame presentation timestamps and checks for an audio stream. Each indexed window starts and ends on actual frame timestamps. [ffprobe documentation](https://ffmpeg.org/ffprobe.html)
- `database.py` creates the `videos` and `video_windows` tables in the same SQLite WAL database as jobs, drafts, and tickets. Local source paths stay in SQLite. The Scout returns at most three candidates from distinct assets and compact source metadata.
- `schemas.py` defines the MCP models. `gateway.py` retains the hash-bound Propose → Commit transaction and unique SQLite idempotency keys. The MCP ticket tools require QA-verified evidence before this transaction is available through the server.
- `skills/SKILL.md` links to the importable six-step investigation skill. `trueforge_config.json` selects Streamable HTTP and lists `commit_ticket` for human approval.
- `policy_review.py` reads completed Verifier jobs and curated camera memory from SQLite. At startup, `database.py` installs the bundled `sops/warehouse_safety_v1.json`. To publish changed rules, add a new numbered file and request its version explicitly.

## Run Scout locally

Run these commands from the repository directory with Python 3.10 or later and FFmpeg and `ffprobe` on `PATH`.

```sh
python -m pip install -r requirements.txt
ffmpeg -f lavfi -i "color=black:s=320x240:r=10:d=14" -c:v mpeg4 cam_01.mp4
python video_index.py cam_01 cam_01.mp4 "synthetic loading dock sample"
python run_demo.py --transport streamable-http
```

The sample is a silent synthetic clip with an operator-supplied label. To label a later window in a longer video, repeat `video_index.py` with the same asset ID and `--from-second 30`. This selects the first available frame at or after 30 seconds. Ends are selected from the available frame timestamps within 20 seconds of the start (or at the last available frame for shorter footage). Use a different asset ID for different source bytes.

## Connect TrueForge

1. In a separate terminal on the same host, run `npx @truefoundry/trueforge` and open [TrueForge](http://localhost:8790). Configure your model provider under **Settings → Models**. [TrueForge quickstart](https://github.com/truefoundry/trueforge/blob/main/docs/quickstart.mdx)
2. In **Settings → Connectors → Add MCP Server**, add `vigilix-video-infra` at `http://127.0.0.1:8000/mcp` using Streamable HTTP. Run `python run_demo.py --transport streamable-http` from this repository. For SSE clients, run `python run_demo.py` and connect at `http://127.0.0.1:8000/sse`.
3. In **Settings → Skills → Import from GitHub**, enter `https://github.com/SIBAM890/Vigilix`, ref `main`, and path `skills/vigilix-incident-audit` after publishing that directory. Enable the skill, attach the Vigilix connector in **Build Agent → Select MCP Tools**, and enable the approval shield for `commit_ticket`. Use the configuration shape in `trueforge_config.json` for API setup. [TrueForge tool approval](https://github.com/truefoundry/trueforge/blob/main/docs/create-agent/overview.mdx) · [TrueForge skills](https://github.com/truefoundry/trueforge/blob/main/docs/skills.mdx)

Call `search_moments` with a query such as `loading dock`. Results contain `asset_id`, `start_s`, `end_s`, `score`, and `warnings`. The score is the fraction of normalized query terms found in the operator's label. For example, `forklift near-miss dock 2` matches `forklifts close call at dock 2`. Dock numbers remain distinct. Below `0.75`, the result carries `LOW_CONFIDENCE`. A source with no audio stream carries `AUDIO_UNAVAILABLE`. Use `get_video_metadata` for the source hash and first and last frame timestamps.

## Verify staged footage

After searching, call `stage_clip_to_sandbox(query)` with the same query. It reruns the ranking, checks the original source hashes, stages only up to three selected windows in a private inbox, and records staged hashes, scores and original frame bounds in SQLite. Newly indexed windows are up to 20 seconds. Older shorter windows remain usable. Only staged video frames are uploaded, with audio presence carried as metadata. Re-stage pending jobs created before window-only staging. Pass the returned `job_id` to `verify_and_redact`. The worker tries the next staged source after a missing, changed or corrupt input. One job retains the final answer and the skipped asset IDs. Successful completion clears the inbox. Abandoned or interrupted jobs retain their staged inputs under `.vigilix/` for retry.

### Configure Daytona

1. Create a Daytona API key and create a Linux snapshot in Daytona that includes `python3`, `ffmpeg`, and `ffprobe`. Install `numpy` and `opencv-python-headless` into the snapshot's Python environment so the Haar cascades are available.
2. In the Vigilix server process environment, set `DAYTONA_API_KEY` to the key and `DAYTONA_SNAPSHOT` to the exact snapshot name. In PowerShell, enter values through the environment using `$env:DAYTONA_API_KEY` and `$env:DAYTONA_SNAPSHOT`. Leave keys out of Git. Restart Vigilix after changing its environment.
3. Run `stage_clip_to_sandbox` and then `verify_and_redact` for the resulting job. `sandbox/daytona_runner.py` creates a disposable sandbox, uploads the candidate, request and fixed worker, downloads the result and approved artifact types, and requests sandbox deletion. For offline tests only, leave the key unset and set `VIGILIX_OFFLINE_TEST=1` to run that worker in a temporary local directory. [Daytona Python SDK](https://www.daytona.io/docs/en/python-sdk/sync/daytona/)

`sandbox/verify_and_redact.py` checks the staged clip hash and both original frame timestamps before preparing the derivative. Its silent review derivative uses 640 × 480 frames at 10 fps. QA compares detected face regions with the encoded result and rescans every output frame at a lower detection threshold. A pass returns a local derivative reference, SHA-256, keyframe and frame/region counts. A low score, short window or QA disagreement returns a pixelated contact sheet. The frontal-face detector can miss faces, and a QA pass does not establish that an incident occurred.

## Review verified evidence

Call `review_evidence(job_id, sop_version=1)` with the Verifier job ID. It rechecks the file hash, then returns the asset ID, original PTS bounds, derivative hash, audio status, checked-frame and face-region counts, skipped cameras, exact SOP, and advisory memory. `get_sop(version)` and `get_memory(asset_id)` also support independent read-only lookups.

With `GEMINI_API_KEY` set, `review_evidence` can send one keyframe extracted from the hash-verified redacted derivative to Gemini 2.5 Flash when no operator observation exists. Use footage cleared for that service. The interpreter accepts only three nullable boolean fields and has no tools. Its output is advisory. Ticket eligibility still requires a structured operator observation. When the key is absent or the service fails, follow the same operator workflow below. [Gemini structured output](https://ai.google.dev/gemini-api/docs/structured-output)

A QA pass establishes that the media passed verification. If the derivative has no recorded incident observation, the review returns `NEEDS_INCIDENT_OBSERVATION` with no severity. A local operator who has reviewed the derivative can record observed facts with:

```sh
python policy_review.py record-observation observation.json
```

Provide the returned `job_id` and `derivative_sha256`, plus any observed boolean fields from `intersecting_paths`, `evasive_action`, and `occupied_zone_entry`. Omit a fact if it is unknown. Repeating the command replaces that job's observation after another integrity check. Call `review_evidence` again to apply the SOP in rule order. An observation that satisfies no rule returns `INCONCLUSIVE`.

To replace one asset's cross-run memory, run `python policy_review.py import-memory camera.json`. Both commands accept `--db PATH` and default to `vigilix.db` in the current directory. Use only operator-curated aliases, verified clock offsets, adjudicated patterns and approved case references. A synthetic memory document could contain:

```json
{"asset_id":"cam_03","aliases":["West dock"],"false_positive_patterns":["AFTERNOON_GLARE"]}
```

Memory supplies context for the reviewer. A glare pattern cannot lower a matched severity, and a clock offset cannot alter the reported source PTS.

## Draft a ticket for approval

After a `MATCHED_RULE` review, call `propose_ticket(title, job_id=..., sop_version=...)` with the reviewed job and SOP version. The gateway rechecks the derivative and observation, derives the severity, and returns a `draft_id`, `args_hash`, readable preview and structured `arguments`. The evidence includes the asset, original PTS window, SOP identity and version, hash-bound observation, audio availability and skipped cameras. The verification job ID identifies the evidence record in SQLite.

Proposing creates a draft only. Identical proposals reuse the existing draft and report its current status. A client using the older title, severity and evidence-hash inputs can still draft when the hash identifies a single verified job and the severity agrees with its review. Use an explicit job ID when jobs share a derivative.

### Approve and commit

Present the full proposal to the operator. In a trusted terminal on the Vigilix host, run the following from the server's working directory, replacing the two positional arguments. Use `--db PATH` if the server uses a custom database.

```sh
python gateway.py DRAFT_ID ARGS_HASH
```

Compare the printed canonical payload against the proposal. Type `APPROVED` or `DENIED`. Keep this terminal and the database write access under operator control. The local decision is bound to the draft and hash. TrueForge's Allow / Deny card is a separate client checkpoint and does not write the local decision.

After recording approval, call `commit_ticket` through the TrueForge approval card with `draft_id`, `args_hash`, and all top-level fields from `arguments`. Keep `evidence` nested and preserve null fields. The gateway revalidates the proposal and evidence before creating a mock ticket. A mismatched or unsupported legacy draft requires a new reviewed proposal.

Set `VIGILIX_MOCK_TICKET_TIMEOUT=1` in the server environment to simulate losing the first response after the adapter writes the ticket. On `TIMEOUT`, retry the same approved draft. The gateway returns `ALREADY_EXECUTED` with the original ticket ID, without restaging evidence. The incident brief records when a retry recovers the timed-out response.

## Read the incident brief

Call `get_incident_report(job_id, sop_version=1)` to render the verdict, asset, source PTS, redacted path and hash, SOP, limitations, approval and ticket status, and audit references. Supply the optional `draft_id` to report a specific proposal. When an approved draft exists, the default brief uses its recorded verdict and evidence details. Inconclusive runs include the reason and any available contact sheet.

## Tests

```sh
python -m pip install pytest
python -m pytest
```

Put FFmpeg and ffprobe on PATH so the media tests run. Tests use temporary SQLite databases, synthetic footage, and mocked external calls. They cover camera fallback, redaction and confidence blocks, denied or missing approval, and ticket timeout with a duplicate-safe retry.
