"""Group a day's videos/photos into meaningful groups.
Adaptive sampling -> scene cuts (PySceneDetect) -> AI embeddings (MobileNetV2 ONNX)
-> change points inside scenes (ruptures) -> HDBSCAN across everything -> best shot per group.
Usage: python group_frames.py <videos_dir> <photos_dir|-> <out_dir>
"""
import sys, os, re, json, glob, subprocess
import numpy as np, cv2, imagehash
from PIL import Image
from scenedetect import detect, AdaptiveDetector
import ruptures as rpt
from sklearn.cluster import HDBSCAN

VDIR, PDIR, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
import onnxruntime as ort
sess = ort.InferenceSession(f"{HERE}/models/mnv2_emb.onnx", providers=["CPUExecutionProvider"])
face = cv2.FaceDetectorYN.create(f"{HERE}/models/yunet.onnx", "", (320, 320), 0.7)

def frames_at(path, fps, start=0.0, dur=None, w=320):
    """Decode small frames with ffmpeg at a given rate."""
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", path]
    if dur: cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-vf", f"fps={fps},scale={w}:-2", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    p = subprocess.run(cmd, capture_output=True)
    pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:stream_side_data=rotation",
                         "-of", "json", path], capture_output=True, text=True)
    s = json.loads(pr.stdout)["streams"][0]; W, H = s["width"], s["height"]
    rot = any(abs(int(d.get("rotation", 0))) == 90 for d in s.get("side_data_list", []))
    if rot: W, H = H, W
    h = int(round(w * H / W / 2) * 2)
    a = np.frombuffer(p.stdout, np.uint8)
    n = a.size // (w * h * 3)
    return [a[i*w*h*3:(i+1)*w*h*3].reshape(h, w, 3) for i in range(n)]

USE_SIGLIP = os.environ.get("EMB") == "siglip"
if USE_SIGLIP:
    sig = ort.InferenceSession(f"{HERE}/models/siglip2_vision.onnx", providers=["CPUExecutionProvider"])

def embed(img):
    if USE_SIGLIP:
        x = cv2.resize(img, (256, 256), interpolation=cv2.INTER_CUBIC)[:, :, ::-1].astype(np.float32) / 255.0
        x = ((x - 0.5) / 0.5).transpose(2, 0, 1)[None]
        v = sig.run(["pooler_output"], {"pixel_values": x})[0].ravel()
        return v / (np.linalg.norm(v) + 1e-9)
    b = cv2.dnn.blobFromImage(cv2.resize(img, (224, 224)), 1/255.0, (224, 224), swapRB=True)
    b = (b - np.array([0.485, 0.456, 0.406]).reshape(1, 3, 1, 1)) / np.array([0.229, 0.224, 0.225]).reshape(1, 3, 1, 1)
    v = sess.run(["472"], {sess.get_inputs()[0].name: b.astype(np.float32)})[0].ravel()
    return v / (np.linalg.norm(v) + 1e-9)

def quality(img):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    sharp = cv2.Laplacian(g, cv2.CV_64F).var(); m = g.mean()
    light = 1 - min(1, abs(m - 125) / 125)
    face.setInputSize((img.shape[1], img.shape[0])); _, f = face.detect(img)
    nf = 0 if f is None else len(f)
    return dict(sharp=float(sharp), light=float(light), faces=int(nf))

def taken(name):
    m = re.search(r"(\d{2})[-_]?(\d{2})[-_]?(\d{2})(?=[_.])", os.path.basename(name).split("_", 1)[-1]) or re.search(r"_(\d{2})(\d{2})(\d{2})", name)
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else 0

import time
T0 = time.time()
PROG = dict(stage="starting", model="SigLIP 2" if os.environ.get("EMB") == "siglip" else "MobileNetV2")
def prog(**kw):
    PROG.update(kw); PROG["elapsed"] = round(time.time() - T0, 1)
    d = PROG.get("emb_done", 0); n = PROG.get("emb_total", 0)
    if d and PROG.get("emb_sec"): PROG["frames_per_sec"] = round(d / PROG["emb_sec"], 2)
    tmp = f"{OUT}/progress.json.tmp"; json.dump(PROG, open(tmp, "w")); os.replace(tmp, f"{OUT}/progress.json")
VIDS = sorted(glob.glob(f"{VDIR}/*.mp4"))
prog(videos_total=len(VIDS), videos_done=0, emb_done=0, emb_total=0, emb_sec=0.0)
items = []  # one per sampled frame
stats = dict(videos=0, seconds=0.0, sampled=0, dense_seconds=0, scenes=0, segments=0)
for vi, v in enumerate(VIDS):
    base, t0 = os.path.basename(v), taken(os.path.basename(v))
    prog(stage="sampling frames", file=base)
    # 1) adaptive sampling: 1 fps everywhere, 4 fps where the picture changes a lot
    coarse = frames_at(v, 1)
    diffs = [0.0] + [float(np.mean(cv2.absdiff(coarse[i], coarse[i-1]))) for i in range(1, len(coarse))]
    thr = max(12.0, float(np.percentile(diffs, 75)))
    busy = [i for i, d in enumerate(diffs) if d > thr]
    samples = [(float(i), f) for i, f in enumerate(coarse)]
    for i in busy:
        extra = frames_at(v, 4, start=max(0, i - 1), dur=1.0)
        samples += [(max(0, i - 1) + k / 4, f) for k, f in enumerate(extra) if k % 4]
    samples.sort(key=lambda x: x[0])
    prog(stage="finding scene cuts", sampled=stats["sampled"] + len(samples), emb_total=PROG["emb_total"] + len(samples))
    stats["videos"] += 1; stats["seconds"] += len(coarse); stats["sampled"] += len(samples); stats["dense_seconds"] += len(busy)
    # 2) hard scene cuts with PySceneDetect's adaptive detector
    prox = f"{OUT}/_proxy_{base}"
    if not os.path.exists(prox):
        subprocess.run(["ffmpeg","-v","error","-y","-i",v,"-vf","scale=240:-2,fps=15","-an","-c:v","libx264","-preset","ultrafast","-crf","28",prox],check=True)
    cuts = [0.0] + [s[0].seconds for s in detect(prox, AdaptiveDetector())[1:]]
    stats["scenes"] += len(cuts)
    prog(stage="AI embeddings", scenes=stats["scenes"])
    E = []
    for j, (_, f) in enumerate(samples):
        te = time.time(); E.append(embed(f)); PROG["emb_sec"] += time.time() - te; PROG["emb_done"] += 1
        if j % 5 == 0:
            rate = PROG["emb_done"] / max(PROG["emb_sec"], 1e-6)
            prog(eta_embed_sec=round((PROG["emb_total"] - PROG["emb_done"]) / rate, 1))
    E = np.array(E)
    # 3) gradual changes inside each scene from the embedding sequence (ruptures)
    bounds = set(cuts)
    for a, b in zip(cuts, cuts[1:] + [1e9]):
        idx = [k for k, (t, _) in enumerate(samples) if a <= t < b]
        if len(idx) >= 8:
            algo = rpt.KernelCPD(kernel="rbf", min_size=4).fit(E[idx])
            for bp in algo.predict(pen=3.0)[:-1]: bounds.add(samples[idx[bp]][0])
    bounds = sorted(bounds)
    for k, (t, f) in enumerate(samples):
        seg = sum(1 for x in bounds if x <= t) - 1
        items.append(dict(src=base, kind="video", t=t, clock=t0 + t, seg=f"{base}#{seg}", emb=E[k], img=f,
                          phash=imagehash.phash(Image.fromarray(f[:, :, ::-1])), **quality(f)))
    stats["segments"] += len(bounds)
    prog(videos_done=vi + 1, segments=stats["segments"])

if PDIR != "-":
    for p in sorted(glob.glob(f"{PDIR}/*.jpg")):
        im = cv2.imread(p); h, w = im.shape[:2]; im = cv2.resize(im, (320, int(320 * h / w) // 2 * 2))
        items.append(dict(src=os.path.basename(p), kind="photo", t=0, clock=taken(os.path.basename(p)), seg=os.path.basename(p),
                          emb=embed(im), img=im, phash=imagehash.phash(Image.fromarray(im[:, :, ::-1])), **quality(im)))

prog(stage="grouping (HDBSCAN)", file="")
# 4) one row per segment (mean embedding), then HDBSCAN across all clips + photos, with time as a hint
segs = {}
for it in items: segs.setdefault(it["seg"], []).append(it)
keys = list(segs)
X = np.array([np.mean([i["emb"] for i in segs[k]], 0) for k in keys]); X /= np.linalg.norm(X, axis=1, keepdims=True)
clock = np.array([np.mean([i["clock"] for i in segs[k]]) for k in keys]) / 3600.0
F = np.hstack([X, (clock / 1.5)[:, None] * 0.35])  # hours apart pushes groups apart, gently
lab = HDBSCAN(min_cluster_size=2, min_samples=1, metric="euclidean", copy=True).fit_predict(F)
nxt = lab.max() + 1
for i in range(len(lab)):
    if lab[i] < 0: lab[i] = nxt; nxt += 1  # leftovers become their own small group

# 5) inside each group: drop look-alikes (phash), rank by quality, keep the best
groups = []
for g in sorted(set(lab), key=lambda g: min(clock[lab == g])):
    mem = [it for k, l in zip(keys, lab) if l == g for it in segs[k]]
    smax = max(1.0, max(m["sharp"] for m in mem))
    for m in mem: m["score"] = 0.45 * min(1, m["sharp"] / smax) + 0.25 * m["light"] + 0.3 * min(1, m["faces"] / 2)
    mem.sort(key=lambda m: -m["score"])
    uniq = []
    for m in mem:
        if all(m["phash"] - u["phash"] > 10 and float(m["emb"] @ u["emb"]) < 0.80 for u in uniq): uniq.append(m)
    hh = int(min(m["clock"] for m in mem)); groups.append(dict(
        group=len(groups) + 1, start=f"{hh//3600:02d}:{hh%3600//60:02d}", frames=len(mem), distinct=len(uniq),
        segments=len({m['seg'] for m in mem}), sources=sorted({m["src"] for m in mem}),
        best=[dict(src=u["src"], kind=u["kind"], t=round(u["t"], 2), score=round(u["score"], 3), faces=u["faces"]) for u in uniq[:6]],
        _imgs=[u["img"] for u in uniq[:6]]))

# contact sheet: one row per group
TH = 150
rows = []
for g in groups:
    tiles = [cv2.resize(im, (int(im.shape[1] * TH / im.shape[0]), TH)) for im in g.pop("_imgs")]
    label = np.full((TH, 170, 3), 30, np.uint8)
    for j, s in enumerate([f"Group {g['group']}", g["start"], f"{g['frames']} frames", f"{g['distinct']} distinct", f"{len(g['sources'])} file(s)"]):
        cv2.putText(label, s, (8, 26 + j * 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6 if j else 0.7, (255, 255, 255), 1 + (j == 0), cv2.LINE_AA)
    rows.append(np.hstack([label] + tiles))
Wmax = max(r.shape[1] for r in rows)
sheet = np.vstack([np.hstack([r, np.zeros((TH, Wmax - r.shape[1], 3), np.uint8)]) for r in rows])
cv2.imwrite(f"{OUT}/groups_sheet.jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
json.dump(dict(stats=stats, groups=groups), open(f"{OUT}/groups.json", "w"), indent=1)
print(json.dumps(stats)); print("groups:", len(groups), [(g["group"], g["start"], g["frames"], g["distinct"]) for g in groups])
prog(stage="done", groups=len(groups), group_list=[dict(group=g['group'], start=g['start'], frames=g['frames'], distinct=g['distinct']) for g in groups])
