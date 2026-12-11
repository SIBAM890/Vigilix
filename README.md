# Vigilix

Vigilix is an evidence-first incident investigation agent for the Code Relay 5.0 TrueForge track. SightClip is its reusable video infrastructure. Step 1 implements the Scout stage for synthetic and open-source video.

## Architecture

- `server.py` publishes SightClip's FastMCP search and metadata tools. Both advertise `readOnlyHint=True` and `destructiveHint=False`. The existing verification and ticket tools advertise their write and approval hints and block calls that require sandbox evidence.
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

```sh
python -m unittest -v test_phase2
```

The suite exercises the Scout contract through an MCP client session, checks approval hints, and ensures ticket calls are blocked without QA evidence. With FFmpeg and `ffprobe` on `PATH`, it also generates a silent video to check real PTS and rejection of a corrupt input.

Step 1 covers indexed label search. Automated incident recognition, Daytona verification and redaction QA, SOP and memory lookup, and evidence-backed ticket execution are follow-on stages. The full failure drills cover same-job camera fallback, contact sheets for blocked evidence, and ticket recovery after adapter failure or repeated commits.
