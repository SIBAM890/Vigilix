"""Fixed worker entry point. Run in a private directory containing source.bin and request.json."""

import hashlib
import json
import subprocess
from pathlib import Path

import cv2
import numpy as np


def media(*args):
    result = subprocess.run(args, capture_output=True, timeout=120)
    if result.returncode or result.stderr.strip():
        raise ValueError("Media processing failed")
    return result.stdout


def faces(detector, frame, neighbors):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=neighbors, minSize=(20, 20))


def verify(request):
    source = Path("source.bin")
    with source.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != (request.get("staged_sha256") or request["source_sha256"]):
        raise ValueError("Source digest changed")

    probe = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-of", "json"]
    frames = json.loads(media(*probe, "-select_streams", "V:0", "-show_entries",
                              "frame=pts_time", str(source))).get("frames", [])
    times = {float(frame["pts_time"]) for frame in frames if "pts_time" in frame}
    start, end = request["start_pts"], request["end_pts"]
    # ffprobe reports frame PTS to six decimal places.
    duration = round(end - start, 6)
    if start not in times or end not in times or not 0 < duration <= 30:
        raise ValueError("Window does not match source frame timestamps")
    has_audio = request.get("source_has_audio")
    if has_audio is None:
        streams = json.loads(media(*probe, "-show_entries", "stream=codec_type", str(source)))["streams"]
        has_audio = any(stream["codec_type"] == "audio" for stream in streams)

    # Work in a bounded review resolution and cadence. Preserve absolute PTS until after trim.
    filters = (f"trim=start={start:.6f}:end={end:.6f},setpts=PTS-STARTPTS,fps=10,"
               "scale=640:480:force_original_aspect_ratio=decrease,pad=640:480:(ow-iw)/2:(oh-ih)/2")
    media("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file", "-copyts",
          "-i", str(source), "-map", "0:V:0", "-an", "-vf", filters, "frame-%04d.png")
    paths = sorted(Path().glob("frame-*.png"))
    if not paths:
        raise ValueError("No decodable frames in the review window")

    detector = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if detector.empty():
        raise RuntimeError("Missing face detector")
    regions = []
    for index, path in enumerate(paths):
        frame = cv2.imread(str(path))
        boxes = faces(detector, frame, 5)
        regions.append(boxes)
        for x, y, w, h in boxes:
            roi = frame[y:y+h, x:x+w]
            roi[:] = cv2.GaussianBlur(roi, (0, 0), max(5, w / 5))
        if not cv2.imwrite(f"blur-{index+1:04d}.png", frame):
            raise OSError("Could not write review frame")

    media("ffmpeg", "-nostdin", "-v", "error", "-framerate", "10", "-i", "blur-%04d.png",
          "-c:v", "ffv1", "-pix_fmt", "bgr0", "review.mkv")
    # Inspect the actual encoded derivative and compare each originally detected region.
    media("ffmpeg", "-nostdin", "-v", "error", "-i", "review.mkv", "qa-%04d.png")
    qa_paths = sorted(Path().glob("qa-*.png"))
    if len(qa_paths) != len(paths):
        raise ValueError("Encoded frame count differs")
    flagged = []
    for index, path in enumerate(qa_paths):
        checked = cv2.imread(str(path))
        original = cv2.imread(str(paths[index]))
        failed = len(faces(detector, checked, 2)) > 0
        for x, y, w, h in regions[index]:
            raw = original[y:y+h, x:x+w]
            region = checked[y:y+h, x:x+w]
            if np.array_equal(raw, region) or cv2.Laplacian(region, cv2.CV_64F).var() >= cv2.Laplacian(raw, cv2.CV_64F).var():
                failed = True
        if failed:
            flagged.append(index)

    status = "QA_PASSED"
    reasons = []
    if flagged:
        status = "BLOCKED_REDACTION"
        reasons.append("Redaction QA flagged residual face detections or insufficient blur")
    else:
        if request["score"] < 0.75:
            reasons.append(f"Retrieval score {request['score']:.6g} is below 0.75")
        if duration < 10:
            reasons.append("Source window is shorter than 10 seconds")
        if len(paths) < 100:
            reasons.append(f"Only {len(paths)} frames were checked (minimum 100)")
        if abs(len(paths) / 10 - duration) > 0.101:
            reasons.append("Decoded duration differs from the source PTS window by more than 0.101 seconds")
        if reasons:
            status = "INCONCLUSIVE"
    result = dict(decode_status="VALID", qa_status=status, source_pts=start, end_pts=end,
                  frames_checked=len(paths), face_regions=sum(map(len, regions)), has_audio=has_audio)
    if reasons:
        result["error_message"] = "; ".join(reasons)
    if status == "QA_PASSED":
        media("ffmpeg", "-nostdin", "-v", "error", "-skip_frame", "nokey", "-i", "review.mkv",
              "-frames:v", "1", "keyframe.png")
        result["derivative_sha256"] = hashlib.sha256(Path("review.mkv").read_bytes()).hexdigest()
    else:
        # Even a detector disagreement must not expose an unredacted face on the sheet.
        samples = flagged or [0, len(paths)//2, len(paths)-1]
        tiles = []
        for index in samples[:6]:
            frame = cv2.imread(str(qa_paths[index]))
            pixelated = cv2.resize(frame, (12, 9), interpolation=cv2.INTER_AREA)
            tiles.append(cv2.resize(pixelated, (160, 120), interpolation=cv2.INTER_NEAREST))
        if not cv2.imwrite("contact.png", np.hstack(tiles)):
            raise OSError("Could not write contact sheet")
    return result


if __name__ == "__main__":
    cv2.setNumThreads(1)
    try:
        report = verify(json.loads(Path("request.json").read_text(encoding="utf-8")))
    except ValueError:
        report = {"decode_status": "CORRUPT", "qa_status": "QA_FAILED"}
    Path("result.json").write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
