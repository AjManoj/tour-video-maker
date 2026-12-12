"""Download the AI models Group my day needs into grouping/models (skips files already there).
Sources: OpenCV Zoo (GitHub) and onnx-community/siglip2-base-patch16-256-ONNX (Hugging Face)."""
import sys, urllib.request
from pathlib import Path
M = Path(__file__).resolve().parent / "models"
ZOO = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models"
HF = "https://huggingface.co/onnx-community/siglip2-base-patch16-256-ONNX/resolve/main"
FILES = {
    "yunet.onnx": f"{ZOO}/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "sface.onnx": f"{ZOO}/face_recognition_sface/face_recognition_sface_2021dec.onnx",
    "mnv2.onnx": f"{ZOO}/image_classification_mobilenet/image_classification_mobilenetv2_2022apr.onnx",
    "siglip2_vision.onnx": f"{HF}/onnx/vision_model.onnx",
    "siglip2_text_q.onnx": f"{HF}/onnx/text_model_quantized.onnx",
    "siglip2_tokenizer.json": f"{HF}/tokenizer.json",
}
def main():
    M.mkdir(parents=True, exist_ok=True)
    for name, url in FILES.items():
        dst = M / name
        if dst.exists() and dst.stat().st_size > 1000: continue
        print(f"Downloading {name} ...", flush=True)
        tmp = dst.with_suffix(dst.suffix + ".part")
        urllib.request.urlretrieve(url, tmp); tmp.replace(dst)
    emb = M / "mnv2_emb.onnx"
    if not emb.exists():  # MobileNetV2 with its 1280-number feature layer exposed
        import onnx
        m = onnx.load(str(M / "mnv2.onnx"))
        m.graph.output.append(onnx.helper.make_tensor_value_info("472", onnx.TensorProto.FLOAT, None))
        onnx.save(m, str(emb))
    print("Models ready.")
if __name__ == "__main__":
    sys.exit(main())
