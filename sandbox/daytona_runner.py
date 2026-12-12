"""Run the same versioned worker in Daytona or an explicitly enabled offline subprocess."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from src.schemas import VerifyResponse
from src.video_index import file_sha256

WORKER = Path(__file__).with_name("verify_and_redact.py")
REMOTE = "/tmp/sightclip"


def backend():
    if os.getenv("DAYTONA_API_KEY"):
        if not os.getenv("DAYTONA_SNAPSHOT"):
            raise ValueError("Set DAYTONA_SNAPSHOT to a prepared media snapshot.")
        return "daytona"
    if os.getenv("VIGILIX_OFFLINE_TEST") == "1":
        return "offline"
    raise ValueError("Configure Daytona or explicitly enable the offline test worker.")


def run_candidate(source, request, destination, job_id):
    mode = backend()
    with TemporaryDirectory(prefix="sightclip-worker-") as scratch:
        work = Path(scratch)
        (work / "request.json").write_text(json.dumps(request), encoding="utf-8")
        client = box = None
        try:
            if mode == "daytona":
                from daytona import CreateSandboxFromSnapshotParams, Daytona

                client = Daytona()
                box = client.create(CreateSandboxFromSnapshotParams(
                    snapshot=os.environ["DAYTONA_SNAPSHOT"], auto_stop_interval=10, auto_delete_interval=0,
                ))
                box.fs.create_folder(REMOTE, "700")
                for local, name in [(source, "source.bin"), (WORKER, "worker.py"), (work / "request.json", "request.json")]:
                    box.fs.upload_file(str(local), f"{REMOTE}/{name}")
                execution = box.process.exec("python3 worker.py", cwd=REMOTE, timeout=240)
                if execution.exit_code != 0:
                    raise RuntimeError("Daytona media worker failed.")
                box.fs.download_file(f"{REMOTE}/result.json", str(work / "result.json"))
            else:
                shutil.copyfile(source, work / "source.bin")
                subprocess.run([sys.executable, "-B", str(WORKER)], cwd=work, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=240)

            fields = json.loads((work / "result.json").read_text(encoding="utf-8"))
            allowed = {"decode_status", "qa_status", "source_pts", "end_pts", "frames_checked",
                       "face_regions", "has_audio", "derivative_sha256", "error_message"}
            if fields.keys() - allowed:
                raise ValueError("Unexpected worker response fields.")
            result = VerifyResponse(job_id=job_id, **fields)
            if result.decode_status == "CORRUPT" and result.qa_status == "QA_FAILED":
                return result
            if (result.decode_status != "VALID" or result.source_pts != request["start_pts"]
                    or result.end_pts != request["end_pts"] or result.frames_checked < 1 or result.has_audio is None):
                raise ValueError("Worker result does not match the staged window.")
            if result.qa_status == "QA_PASSED":
                duration = round(result.end_pts - result.source_pts, 6)
                if request["score"] < 0.75 or duration < 10 or result.frames_checked < 100:
                    raise ValueError("Candidate is ineligible for a QA pass.")
                names = ["review.mkv", "keyframe.png"]
            elif result.qa_status in ("BLOCKED_REDACTION", "INCONCLUSIVE") and result.derivative_sha256 is None:
                names = ["contact.png"]
            else:
                raise ValueError("Unexpected worker outcome.")
            destination.mkdir(parents=True)
            for name in names:
                if box:
                    box.fs.download_file(f"{REMOTE}/{name}", str(work / name))
                if name == "review.mkv" and file_sha256(work / name) != result.derivative_sha256:
                    raise ValueError("Derivative hash mismatch.")
                shutil.copyfile(work / name, destination / name)
            if result.qa_status == "QA_PASSED":
                result.sandbox_path = str(destination / "review.mkv")
                result.keyframe = str(destination / "keyframe.png")
            else:
                result.contact_sheet = str(destination / "contact.png")
            return result
        finally:
            if box is not None:
                client.delete(box)
