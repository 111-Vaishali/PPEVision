import gc
import os

import cv2
import torch
from ultralytics import YOLO

# Fewer CPU threads means less temporary memory on small servers.
torch.set_num_threads(1)

MODEL_PATH = os.path.join(os.path.dirname(__file__), "models", "best.pt")

# 640 matches training. Set IMGSZ=416 in Render's environment to fit 512 MB.
IMGSZ = int(os.getenv("IMGSZ", "640"))

model = YOLO(MODEL_PATH)
model.fuse()  # merges layers: slightly faster and lighter

VIOLATION_CLASSES = {
    "no_helmet",
    "no_goggle",
    "no_gloves",
    "no_boots",
    "none",
}


def detect_image(image_path):
    print("AI ANALYSIS STARTED", flush=True)

    if not os.path.exists(image_path):
        raise FileNotFoundError(f"Image file not found: {image_path}")

    image = cv2.imread(image_path)
    if image is None:
        raise ValueError(f"Could not read image: {image_path}")

    # Downscale large uploads before inference to save memory.
    height, width = image.shape[:2]
    if max(height, width) > IMGSZ:
        scale = IMGSZ / max(height, width)
        image = cv2.resize(
            image,
            (max(1, int(width * scale)), max(1, int(height * scale))),
        )

    print("Running YOLO inference", flush=True)

    try:
        with torch.inference_mode():
            results = model.predict(
                source=image,
                imgsz=IMGSZ,
                conf=0.25,
                device="cpu",
                verbose=False,
                stream=False,
            )

            detections = []
            violations = set()

            for result in results:
                for box in result.boxes:
                    class_id = int(box.cls[0])
                    class_name = model.names[class_id]
                    confidence = float(box.conf[0])
                    coordinates = box.xyxy[0].tolist()

                    detections.append({
                        "class": class_name,
                        "confidence": round(confidence, 3),
                        "box": [round(v, 2) for v in coordinates],
                    })

                    if class_name in VIOLATION_CLASSES:
                        violations.add(class_name)

            status = "VIOLATION" if violations else "SAFE"

            print("YOLO inference completed", flush=True)

            return {
                "status": status,
                "violations": sorted(violations),
                "detections": detections,
            }

    finally:
        del image
        gc.collect()