# Vigilix

Vigilix is an evidence-first incident investigation agent for the Code Relay 5.0 TrueForge track. SightClip implements Scout retrieval and Verifier processing for synthetic and open-source video. The Policy Reviewer applies a versioned warehouse SOP to observations from a reviewed derivative.

## Architecture

- `server.py` exposes read-only search and metadata tools and two write tools for staging and verification. Both write tools declare `readOnlyHint=False` and `destructiveHint=False`. Ticket execution remains gated.
- `video_index.py` indexes operator-labeled windows from local video. A fixed `ffprobe` command reads frame presentation timestamps and checks for an audio stream. Each indexed window starts and ends on actual frame timestamps. [ffprobe documentation](https://ffmpeg.org/ffprobe.html)
- `database.py` creates the `videos` and `video_windows` tables in the same SQLite WAL database as jobs, drafts, and tickets. Local source paths stay in SQLite. The Scout returns at most three candidates from distinct assets and compact source metadata.
- `schemas.py` defines the MCP models. `gateway.py` retains the hash-bound Propose → Commit transaction and unique SQLite idempotency keys. The MCP ticket tools require QA-verified evidence before this transaction is available through the server.
- `skills/SKILL.md` describes the investigation workflow and the Scout handoff. `trueforge_config.json` selects Streamable HTTP and lists `commit_ticket` for human approval.
- `policy_review.py` reads completed Verifier jobs and curated camera memory from SQLite. At startup, `database.py` installs the bundled `sops/warehouse_safety_v1.json`. To publish changed rules, add a new numbered file and request its version explicitly.

## Run Scout locally

Run these commands from the repository directory with Python 3.10 or later and FFmpeg and `ffprobe` on `PATH`.

```sh
python -m pip install -r requirements.txt
ffmpeg -f lavfi -i "color=black:s=320x240:r=10:d=14" -c:v mpeg4 cam_01.mp4
python video_index.py cam_01 cam_01.mp4 "synthetic loading dock sample"
python run_demo.py --transport streamable-http
```

The sample is a silent synthetic clip with an operator-supplied label. To label a later window in a longer video, repeat `video_index.py` with the same asset ID and `--from-second 30`. This selects the first available frame at or after 30 seconds. Ends are selected from the available frame timestamps within 12 seconds of the start. Use a different asset ID for different source bytes.

In TrueForge, use the connector URL `http://127.0.0.1:8000/mcp` and the approval settings in `trueforge_config.json`. For clients using the existing SSE endpoint, run `python run_demo.py` and use `http://127.0.0.1:8000/sse`.

Call `search_moments` with a query such as `loading dock`. Results contain `asset_id`, `start_s`, `end_s`, `score`, and `warnings`. The score is the fraction of distinct query terms found in the operator's label. Below `0.75`, the result carries `LOW_CONFIDENCE`. A source with no audio stream carries `AUDIO_UNAVAILABLE`. Use `get_video_metadata` for the source hash and first and last frame timestamps.

## Verify staged footage

After searching, call `stage_clip_to_sandbox(query)` with the same query. It reruns the ranking, copies up to three sources into a private inbox beside the database and records their hashes, scores and frame bounds in SQLite. Pass the returned `job_id` to `verify_and_redact`. The worker tries the next staged source after a missing, changed or corrupt input. One job retains the final answer and the skipped asset IDs. Successful completion clears the inbox. Abandoned or interrupted jobs retain their staged inputs under `.vigilix/` for retry.

For Daytona, set `DAYTONA_API_KEY` and `DAYTONA_SNAPSHOT` in the server environment. Use a Linux snapshot with `python3`, FFmpeg, ffprobe, NumPy and the OpenCV Python wheel with its Haar cascades. `sandbox/daytona_runner.py` creates a disposable sandbox, uploads the candidate, request and fixed worker, downloads the result and approved artifact types, and requests sandbox deletion. For offline tests only, leave the key unset and set `VIGILIX_OFFLINE_TEST=1` to run that worker in a temporary local directory. [Daytona Python SDK](https://www.daytona.io/docs/en/python-sdk/sync/daytona/)

`sandbox/verify_and_redact.py` checks the source hash and both frame timestamps before trimming. Its silent review derivative uses 640 × 480 frames at 10 fps. QA compares detected face regions with the encoded result and rescans every output frame at a lower detection threshold. A pass returns a local derivative reference, SHA-256, keyframe and frame/region counts. A low score, short window or QA disagreement returns a pixelated contact sheet. The frontal-face detector can miss faces, and a QA pass does not establish that an incident occurred.

## Review verified evidence

Call `review_evidence(job_id, sop_version=1)` with the Verifier job ID. It rechecks the file hash, then returns the asset ID, original PTS bounds, derivative hash, audio status, checked-frame and face-region counts, skipped cameras, exact SOP, and advisory memory. `get_sop(version)` and `get_memory(asset_id)` also support independent read-only lookups.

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

Present the full arguments for human approval. For the gated `commit_ticket` call, pass `draft_id`, `args_hash`, and the fields of `arguments` at the top level, keeping `evidence` nested and preserving null observation fields. TrueForge provides the human approval prompt. The local gateway validates the submitted payload and current evidence. Previously stored ticket drafts without a policy binding require a fresh proposal and approval.

## Tests and current scope

```sh
python -m unittest -v test_phase2 test_verifier test_policy_review
```

The suite exercises the Scout contract through an MCP client session, checks approval hints, and ensures ticket calls are blocked without QA evidence. With FFmpeg and `ffprobe` on `PATH`, it also generates a silent video to check real PTS and rejection of a corrupt input.

Verifier tests use synthetic clips, a simulated detector disagreement and a mocked Daytona failure. Policy and gateway tests cover SOP thresholds, draft deduplication, changed observations, altered evidence and approval argument checks. The downstream ticket timeout/retry drill belongs to a later stage.
