"""Index operator-labeled moments from local synthetic or open-source footage."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import unicodedata
from bisect import bisect_left, bisect_right
from contextlib import closing
from math import isfinite
from pathlib import Path

from pydantic import TypeAdapter

from src.database import DEFAULT_DB_PATH, get_connection, init_db, transaction
from src.schemas import AssetId, CandidateWindow, Timestamp, VideoMetadata

WINDOW_SECONDS = 20
MIN_WINDOW_SECONDS = 10
MIN_CONFIDENCE = 0.75


def probe(path: Path, *options: str) -> dict:
    """Run ffprobe on a local file with fixed diagnostic and output options."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", *options, "-of", "json", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if result.returncode or result.stderr.strip():
        raise ValueError("ffprobe could not read the source video cleanly.")
    return json.loads(result.stdout)


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def tokens(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"\bnear[\s_\-\u2010-\u2015]*miss(?:es)?\b|\bclose[\s-]+call(?:s)?\b",
                        " near_miss ", normalized)
    aliases = {"forklifts": "forklift", "lifttruck": "forklift", "docks": "dock"}
    terms = re.findall(r"near_miss|[^\W_]+", normalized)
    ignored = {"a", "an", "at", "find", "for", "in", "of", "on", "show", "the", "me"}
    return {aliases.get(term, term) for term in terms if term not in ignored}


def index_video(
    asset_id: str,
    source: Path,
    description: str,
    from_second: float = 0.0,
    db_path: Path = DEFAULT_DB_PATH,
) -> VideoMetadata:
    """Index one labeled window, snapping both ends to actual frame PTS values."""
    asset_id = TypeAdapter(AssetId).validate_python(asset_id)
    from_second = TypeAdapter(Timestamp).validate_python(from_second)
    if len(description) > 500 or not tokens(description):
        raise ValueError("Provide a searchable description of at most 500 characters.")

    path = source.resolve(strict=True)
    if not path.is_file():
        raise ValueError("The source must be a local video file.")
    source_sha256 = file_sha256(path)
    streams = probe(path, "-show_streams", "-show_entries", "stream=codec_type").get("streams", [])
    frames = probe(path, "-select_streams", "V:0", "-show_frames", "-show_entries", "frame=pts_time")
    timestamps = (float(frame["pts_time"]) for frame in frames.get("frames", []) if "pts_time" in frame)
    pts = sorted({timestamp for timestamp in timestamps if isfinite(timestamp) and timestamp >= 0})
    start_index = bisect_left(pts, from_second)
    if start_index >= len(pts) - 1:
        raise ValueError("The requested window needs at least two usable video frame timestamps.")

    start = pts[start_index]
    end = pts[bisect_right(pts, start + WINDOW_SECONDS) - 1]
    if end <= start:
        raise ValueError("No second video frame lies within the requested window.")
    if file_sha256(path) != source_sha256:
        raise ValueError("The source video changed during indexing. Retry with a stable file.")

    metadata = VideoMetadata(
        asset_id=asset_id,
        source_sha256=source_sha256,
        first_pts=pts[0],
        last_pts=pts[-1],
        has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
    )
    init_db(db_path)
    with closing(get_connection(db_path)) as conn, transaction(conn):
        saved = conn.execute("SELECT source_sha256 FROM videos WHERE asset_id = ?", (asset_id,)).fetchone()
        if saved and saved["source_sha256"] != source_sha256:
            raise ValueError("This asset ID already identifies different source bytes. Use a new asset ID.")
        conn.execute(
            """
            INSERT INTO videos (asset_id, source_path, source_sha256, first_pts, last_pts, has_audio)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id) DO UPDATE SET source_path = excluded.source_path
            """,
            (asset_id, str(path), source_sha256, metadata.first_pts, metadata.last_pts, metadata.has_audio),
        )
        conn.execute(
            """
            INSERT INTO video_windows (asset_id, start_pts, end_pts, search_text) VALUES (?, ?, ?, ?)
            ON CONFLICT(asset_id, start_pts) DO UPDATE SET end_pts = excluded.end_pts,
                search_text = excluded.search_text
            """,
            (asset_id, start, end, description),
        )
    return metadata


def search_index(query: str, db_path: Path) -> list[CandidateWindow]:
    query_terms = tokens(query)
    if not query_terms:
        return []

    best_by_asset: dict[str, CandidateWindow] = {}
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT w.asset_id, w.start_pts, w.end_pts, w.search_text, v.has_audio
            FROM video_windows AS w JOIN videos AS v USING (asset_id)
            ORDER BY w.asset_id, w.start_pts
            """
        )
        for row in rows:
            score = len(query_terms & tokens(row["search_text"])) / len(query_terms)
            previous = best_by_asset.get(row["asset_id"])
            if score == 0 or (previous and previous.retrieval_score >= score):
                continue

            candidate = CandidateWindow(
                asset_id=row["asset_id"], start_pts=row["start_pts"], end_pts=row["end_pts"], retrieval_score=score,
            )
            if not row["has_audio"]:
                candidate.warnings.append("AUDIO_UNAVAILABLE")
            if score < MIN_CONFIDENCE:
                candidate.warnings.append("LOW_CONFIDENCE")
            if round(candidate.end_pts - candidate.start_pts, 6) < MIN_WINDOW_SECONDS:
                candidate.warnings.append("SHORT_WINDOW")
            best_by_asset[candidate.asset_id] = candidate

    return sorted(best_by_asset.values(), key=lambda window: (-window.retrieval_score, window.asset_id))[:3]


def get_metadata(asset_id: str, db_path: Path) -> VideoMetadata | None:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute(
            "SELECT asset_id, source_sha256, first_pts, last_pts, has_audio FROM videos WHERE asset_id = ?",
            (asset_id,),
        ).fetchone()
    if row is None:
        return None
    return VideoMetadata.model_validate({**dict(row), "has_audio": bool(row["has_audio"])})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asset_id")
    parser.add_argument("source", type=Path)
    parser.add_argument("description")
    parser.add_argument("--from-second", type=float, default=0.0)
    args = parser.parse_args()
    try:
        metadata = index_video(args.asset_id, args.source, args.description, args.from_second)
    except FileNotFoundError as error:
        parser.exit(1, f"Indexing failed. Check that the source exists and ffprobe is on PATH. {error}\n")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Indexing failed. {error}\n")
    print(metadata.model_dump_json())


if __name__ == "__main__":
    main()
