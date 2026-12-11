# Vigilix

Vigilix is an evidence-first incident investigation agent for the Code Relay 5.0 TrueForge track. SightClip implements Scout retrieval and Verifier processing for synthetic and open-source video.

## Architecture

- `server.py` exposes read-only search and metadata tools and two write tools for staging and verification. Both write tools declare `readOnlyHint=False` and `destructiveHint=False`. Ticket execution remains gated.
- `video_index.py` indexes operator-labeled windows from local video. A fixed `ffprobe` command reads frame presentation timestamps and checks for an audio stream. Each indexed window starts and ends on actual frame timestamps. [ffprobe documentation](https://ffmpeg.org/ffprobe.html)
- `database.py` creates the `videos` and `video_windows` tables in the same SQLite WAL database as jobs, drafts, and tickets. Local source paths stay in SQLite. The Scout returns at most three candidates from distinct assets and compact source metadata.
- `schemas.py` defines the MCP models. `gateway.py` retains the hash-bound Propose → Commit transaction and unique SQLite idempotency keys. The MCP ticket tools require QA-verified evidence before this transaction is available through the server.
- `skills/SKILL.md` describes the investigation workflow and the Scout handoff. `trueforge_config.json` selects Streamable HTTP and lists `commit_ticket` for human approval.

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

## Tests and current scope

After searching, call `stage_clip_to_sandbox(query)` with the same query. It reruns the ranking, copies up to three sources into a private inbox beside the database and records their hashes, scores and frame bounds in SQLite. Pass the returned `job_id` to `verify_and_redact`. The worker tries the next staged source after a missing, changed or corrupt input. One job retains the final answer and the skipped asset IDs. Successful completion clears the inbox. Abandoned or interrupted jobs retain their staged inputs under `.vigilix/` for retry.

For Daytona, set `DAYTONA_API_KEY` and `DAYTONA_SNAPSHOT` in the server environment. Use a Linux snapshot with `python3`, FFmpeg, ffprobe, NumPy and the OpenCV Python wheel with its Haar cascades. `sandbox/daytona_runner.py` creates a disposable sandbox, uploads the candidate, request and fixed worker, downloads the result and approved artifact types, and requests sandbox deletion. For offline tests only, leave the key unset and set `VIGILIX_OFFLINE_TEST=1` to run that worker in a temporary local directory. [Daytona Python SDK](https://www.daytona.io/docs/en/python-sdk/sync/daytona/)

`sandbox/verify_and_redact.py` checks the source hash and both frame timestamps before trimming. Its silent review derivative uses 640 × 480 frames at 10 fps. QA compares detected face regions with the encoded result and rescans every output frame at a lower detection threshold. A pass returns a local derivative reference, SHA-256, keyframe and frame/region counts. A low score, short window or QA disagreement returns a pixelated contact sheet. The frontal-face detector can miss faces, and a QA pass does not establish that an incident occurred.

```sh
python -m unittest -v test_phase2 test_verifier
```

The suite exercises the Scout contract through an MCP client session, checks approval hints, and ensures ticket calls are blocked without QA evidence. With FFmpeg and `ffprobe` on `PATH`, it also generates a silent video to check real PTS and rejection of a corrupt input.

Verifier tests use synthetic clips, a simulated detector disagreement and a mocked Daytona failure. SOP and memory lookup, evidence-backed ticket execution and the downstream ticket timeout/retry drill belong to later stages.
