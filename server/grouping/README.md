# Group my day

Groups a day's videos and photos into moments, with live stats in the app (📊 Group my day panel).

Pipeline: adaptive sampling (1 fps, 4 fps where the picture changes) → scene cuts (PySceneDetect)
→ AI embeddings (SigLIP 2 or MobileNetV2, ONNX) → change points inside scenes (ruptures)
→ HDBSCAN across all files with time as a hint → drop look-alikes → best shot per group.

## Setup
    pip install -r requirements-grouping.txt

Put model files in `server/grouping/models/` (not in git):
- `mnv2_emb.onnx`: OpenCV Zoo MobileNetV2 with its 1280-d feature output exposed
- `yunet.onnx`: OpenCV Zoo YuNet face detector
- `siglip2_vision.onnx`: `onnx/vision_model.onnx` from `onnx-community/siglip2-base-patch16-256-ONNX` on Hugging Face

## API
- `POST /api/group/run` `{videos, photos?, out?, model: "siglip"|"mobilenet"}`
- `GET /api/group/status`: live progress JSON
- `GET /api/group/sheet`: contact sheet, one row per group
