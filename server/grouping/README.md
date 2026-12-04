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
- `GET /api/group/result`: groups with names, step types and best shots
- `GET /api/group/media?group=N&clip=3.5`: best shot of a group (photo, or a clip cut from the original)

The analysis is saved per videos folder in `~/.tour_video_maker/groups/`, so re-grouping takes seconds.
With SigLIP 2, add `siglip2_text_q.onnx` (`onnx/text_model_quantized.onnx`) and `siglip2_tokenizer.json`
(`tokenizer.json`) to name groups automatically (airport, plane, beach, dinner, live music…).

## Family recognition (optional, local only)
Add `sface.onnx` (OpenCV Zoo `face_recognition_sface_2021dec.onnx`) to `models/`.
Group my day then groups every face of the day into people. In the app's **Who's who** section, mark which
people are your family; the app saves face *features* (numbers, no photos) to `~/.tour_video_maker/family.json`
on this computer and recognises you on later trips. Shots are then scored by family members recognised,
not by any faces (strangers and bands no longer count). `DELETE /api/family` forgets them.
