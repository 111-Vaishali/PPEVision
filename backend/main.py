import logging
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import cv2
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from detector import detect_image
from video_detector import process_video

logger = logging.getLogger("ppevision")
logging.basicConfig(level=logging.INFO)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024      # 10 MB
MAX_VIDEO_BYTES = 100 * 1024 * 1024     # 100 MB
MAX_VIDEO_SECONDS = 60                  # keeps free-tier CPU jobs reasonable
OUTPUT_MAX_AGE_SECONDS = 60 * 60        # delete annotated videos after 1 hour

app = FastAPI(
    title="PPEVision Inference API",
    description="PPE detection for images and video (YOLO11s)",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://ppevision.vercel.app",
        "https://ppevision-teal.vercel.app",
    ],
    allow_origin_regex=r"https://ppevision.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")


def cleanup_old_outputs() -> None:
    """Delete old annotated videos so the server disk doesn't fill up."""
    now = time.time()
    for path in OUTPUT_DIR.glob("*.mp4"):
        try:
            if now - path.stat().st_mtime > OUTPUT_MAX_AGE_SECONDS:
                path.unlink()
        except OSError:
            pass


@app.get("/")
def root():
    return {"message": "PPEVision Inference API is running", "model": "YOLO11s"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/analyze")
async def analyze_image(file: UploadFile = File(...)):
    request_start = time.perf_counter()
    extension = Path(file.filename or "").suffix.lower()
    input_path = UPLOAD_DIR / f"{uuid.uuid4().hex}{extension}"

    try:
        # 1. File type
        if extension not in IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=415,
                detail="Unsupported file type. Upload a JPG, JPEG, PNG, WEBP or BMP image.",
            )

        # 2. Size (read at most limit + 1 byte so huge files are never fully loaded)
        contents = await file.read(MAX_IMAGE_BYTES + 1)
        if not contents:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        if len(contents) > MAX_IMAGE_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Image exceeds the 10 MB upload limit.",
            )

        # 3. Content: the bytes must really decode as an image
        decoded = cv2.imdecode(np.frombuffer(contents, np.uint8), cv2.IMREAD_COLOR)
        if decoded is None:
            raise HTTPException(
                status_code=422,
                detail="File is not a valid or readable image.",
            )
        del decoded
        input_path.write_bytes(contents)

        # 4. Inference (in a worker thread so the server stays responsive)
        inference_start = time.perf_counter()
        result = await run_in_threadpool(detect_image, str(input_path))
        inference_ms = (time.perf_counter() - inference_start) * 1000

        result["inference_ms"] = round(inference_ms, 1)
        result["total_ms"] = round((time.perf_counter() - request_start) * 1000, 1)
        return result

    except HTTPException:
        raise
    except Exception:
        logger.exception("Image analysis failed")
        raise HTTPException(status_code=500, detail="Image analysis failed.")
    finally:
        input_path.unlink(missing_ok=True)
        await file.close()


@app.post("/analyze-video")
async def analyze_video(file: UploadFile = File(...)):
    request_start = time.perf_counter()
    extension = Path(file.filename or "").suffix.lower()

    video_id = uuid.uuid4().hex
    input_path = UPLOAD_DIR / f"{video_id}.mp4"
    raw_output_path = OUTPUT_DIR / f"{video_id}_annotated.mp4"
    browser_output_path = OUTPUT_DIR / f"{video_id}_browser.mp4"

    try:
        if extension != ".mp4":
            raise HTTPException(status_code=415, detail="Please upload an MP4 video.")

        if shutil.which("ffmpeg") is None:
            logger.error("ffmpeg is not installed on this server")
            raise HTTPException(status_code=503, detail="Video processing is unavailable.")

        cleanup_old_outputs()

        # Save the upload in chunks instead of holding it all in memory
        size = 0
        with input_path.open("wb") as destination:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Video exceeds the 100 MB upload limit.",
                    )
                destination.write(chunk)

        if size == 0:
            raise HTTPException(status_code=400, detail="Uploaded video is empty.")

        # Check it is a real, readable video and not too long
        capture = cv2.VideoCapture(str(input_path))
        frame_count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
        fps = capture.get(cv2.CAP_PROP_FPS)
        opened = capture.isOpened()
        capture.release()

        if not opened or frame_count <= 0:
            raise HTTPException(
                status_code=422,
                detail="File is not a valid or readable video.",
            )
        if fps > 0 and frame_count / fps > MAX_VIDEO_SECONDS:
            raise HTTPException(
                status_code=413,
                detail=f"Video is longer than {MAX_VIDEO_SECONDS} seconds.",
            )

        # Run detection on every frame (blocking work, so use a worker thread)
        summary = await run_in_threadpool(
            process_video, str(input_path), str(raw_output_path)
        )

        # Convert to browser-compatible H.264 MP4
        await run_in_threadpool(
            subprocess.run,
            [
                "ffmpeg", "-y",
                "-i", str(raw_output_path),
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                "-an",
                str(browser_output_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )

        summary["output_filename"] = browser_output_path.name
        summary["processing_ms"] = round((time.perf_counter() - request_start) * 1000, 1)

        return {
            "status": (
                "VIOLATION"
                if summary["violation_frames"] > 0
                else "NO_VIOLATION_DETECTED"
            ),
            "video_url": f"/outputs/{browser_output_path.name}",
            **summary,
        }

    except HTTPException:
        browser_output_path.unlink(missing_ok=True)
        raise
    except subprocess.CalledProcessError as exc:
        logger.error("ffmpeg failed: %s", exc.stderr)
        browser_output_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Video conversion failed.")
    except Exception:
        logger.exception("Video processing failed")
        browser_output_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Video processing failed.")
    finally:
        input_path.unlink(missing_ok=True)
        raw_output_path.unlink(missing_ok=True)
        await file.close()