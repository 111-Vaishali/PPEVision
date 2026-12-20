from ultralytics import YOLO

if __name__ == "__main__":
    model = YOLO("yolo11s.pt")

    results = model.train(
        data="data.yaml",
        epochs=20,
        imgsz=640,
        batch=16,
        patience=15,
        cos_lr=True,
        close_mosaic=10,
        project="runs",
        name="ppe_e50"
    )

    best = YOLO("runs/ppe_e50/weights/best.pt")
    m = best.val(data="data.yaml", split="test")

    print("Training completed!")
    print(f"Precision: {m.box.mp:.3f}")
    print(f"Recall:    {m.box.mr:.3f}")
    print(f"mAP@50:    {m.box.map50:.3f}")
    print(f"mAP@50-95: {m.box.map:.3f}")