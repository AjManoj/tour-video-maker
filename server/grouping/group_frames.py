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
import pickle
MODEL = "siglip" if os.environ.get("EMB") == "siglip" else "mobilenet"
CACHE = f"{OUT}/features_{MODEL}.pkl"
if os.path.exists(CACHE) and os.environ.get("REGROUP") == "1":
    prog(stage="loading saved analysis")
    items, stats = pickle.load(open(CACHE, "rb"))
    for it in items: it["img"] = cv2.imdecode(np.frombuffer(it["img"], np.uint8), cv2.IMREAD_COLOR)
    prog(videos_done=PROG["videos_total"], sampled=stats["sampled"], scenes=stats["scenes"], segments=stats["segments"], emb_done=len(items), emb_total=len(items))
else:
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

    pickle.dump(([dict(it, img=cv2.imencode(".jpg", it["img"], [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()) for it in items], stats), open(CACHE, "wb"))
P = dict(dedupe_cos=0.93 if MODEL == "siglip" else 0.80, phash=10, min_cluster=2, time_w=0.8 if MODEL == "siglip" else 0.35, leaf=MODEL == "siglip", split_cos=0.75 if MODEL == "siglip" else 0.0)
try: P.update(json.loads(os.environ.get("GROUP_PARAMS", "{}")))
except Exception: pass
P.setdefault("family", 3)
if any("faces2" not in it for it in items):
    prog(stage="counting faces (sharper check)")
    fd2 = cv2.FaceDetectorYN.create(f"{HERE}/models/yunet.onnx", "", (320, 320), 0.6)
    for it in items:
        im = cv2.resize(it["img"], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        fd2.setInputSize((im.shape[1], im.shape[0])); _, f = fd2.detect(im)
        it["faces2"] = 0 if f is None else len(f)
    pickle.dump(([dict(it, img=cv2.imencode(".jpg", it["img"], [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()) for it in items], stats), open(CACHE, "wb"))
# --- faces → people (local face recognition with OpenCV SFace) ---
FAMILY_FILE = os.environ.get("FAMILY_FILE") or os.path.expanduser("~/.tour_video_maker/family.json")
SFACE = f"{HERE}/models/sface.onnx"
people, FAM = [], None
if os.path.exists(SFACE):
    if any("face_feats" not in it for it in items):
        prog(stage="recognising faces")
        fdr = cv2.FaceDetectorYN.create(f"{HERE}/models/yunet.onnx", "", (320, 320), 0.6)
        rec = cv2.FaceRecognizerSF.create(SFACE, "")
        for it in items:
            im = cv2.resize(it["img"], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            fdr.setInputSize((im.shape[1], im.shape[0])); _, f = fdr.detect(im)
            it["face_feats"], it["face_crops"] = [], []
            for r in ([] if f is None else f):
                if r[2] < 36 or r[3] < 36: continue  # too small to recognise
                a = rec.alignCrop(im, r); v = rec.feature(a).ravel(); v = v / np.linalg.norm(v)
                it["face_feats"].append(v.astype(np.float32)); it["face_crops"].append(cv2.imencode(".jpg", a, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes())
        pickle.dump(([dict(it, img=cv2.imencode(".jpg", it["img"], [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()) for it in items], stats), open(CACHE, "wb"))
    # group all faces of the day into people
    FF = [(i, k) for i, it in enumerate(items) for k in range(len(it["face_feats"]))]
    if len(FF) >= 2:
        from sklearn.cluster import AgglomerativeClustering
        FX = np.array([items[i]["face_feats"][k] for i, k in FF])
        pl = AgglomerativeClustering(n_clusters=None, distance_threshold=0.6, metric="cosine", linkage="average").fit_predict(FX)
        ids, cnt = np.unique(pl, return_counts=True)
        os.makedirs(f"{OUT}/people", exist_ok=True)
        for rank, c in enumerate(ids[np.argsort(-cnt)][:12]):
            idx = np.where(pl == c)[0]
            if len(idx) < 3: break
            for j, q in enumerate(idx[np.linspace(0, len(idx) - 1, min(6, len(idx))).astype(int)]):
                i, k = FF[q]; open(f"{OUT}/people/p{rank + 1}_{j}.jpg", "wb").write(items[i]["face_crops"][k])
            people.append(dict(id=rank + 1, faces=int(len(idx)), samples=min(6, len(idx))))
            for q in idx: items[FF[q][0]].setdefault("people", set()).add(rank + 1)
        np.save(f"{OUT}/people/face_feats.npy", FX); json.dump([int(x) for x in pl], open(f"{OUT}/people/face_cluster.json", "w"))
        json.dump([[int(i), int(k)] for i, k in FF], open(f"{OUT}/people/face_index.json", "w"))
        cl_rank = {int(c): r + 1 for r, c in enumerate(ids[np.argsort(-cnt)][:12])}
        json.dump({str(k): v for k, v in cl_rank.items()}, open(f"{OUT}/people/cluster_rank.json", "w"))
    # recognise family members saved on this computer
    if os.path.exists(FAMILY_FILE):
        FAM = json.load(open(FAMILY_FILE))
        MEM = [(m["label"], np.array(m["feats"], np.float32)) for m in FAM.get("members", []) if m.get("feats")]
        for it in items:
            found = set()
            for v in it["face_feats"]:
                best = max(((float(np.max(E @ v)), lab) for lab, E in MEM), default=(0, None))
                if best[0] >= FAM.get("threshold", 0.40): found.add(best[1])
            it["family"] = sorted(found)
        if MEM: P["family"] = len(MEM)
        for pp in people: pp["member"] = None  # which family member each person group looks like
        try:
            FX = np.load(f"{OUT}/people/face_feats.npy"); pl = json.load(open(f"{OUT}/people/face_cluster.json")); cr = json.load(open(f"{OUT}/people/cluster_rank.json"))
            for pp in people:
                c = next(int(k) for k, v in cr.items() if v == pp["id"]); fx = FX[np.array(pl) == c]
                sc = [(float(np.mean(np.max(fx @ E.T, 1))), lab) for lab, E in MEM]
                if sc and max(sc)[0] >= FAM.get("threshold", 0.40): pp["member"] = max(sc)[1]
        except Exception: pass
prog(stage="grouping (HDBSCAN)", file="", params=P)
# 4) one row per segment (mean embedding), then HDBSCAN across all clips + photos, with time as a hint
segs = {}
for it in items: segs.setdefault(it["seg"], []).append(it)
keys = list(segs)
X = np.array([np.mean([i["emb"] for i in segs[k]], 0) for k in keys]); X /= np.linalg.norm(X, axis=1, keepdims=True)
clock = np.array([np.mean([i["clock"] for i in segs[k]]) for k in keys]) / 3600.0
F = np.hstack([X, (clock / 1.5)[:, None] * P["time_w"]])  # hours apart pushes groups apart, gently
leaf = P["leaf"] and len(keys) >= P.get("leaf_min_segments", 30)  # small days (few photos): coarser groups
lab = HDBSCAN(min_cluster_size=P["min_cluster"], min_samples=1, metric="euclidean", copy=True, cluster_selection_method="leaf" if leaf else "eom").fit_predict(F)
nxt = lab.max() + 1
for i in range(len(lab)):
    if lab[i] < 0: lab[i] = nxt; nxt += 1  # leftovers become their own small group
# a segment that clearly does not look like the rest of its group gets its own group
for g in set(lab.tolist()):
    idx = np.where(lab == g)[0]
    if len(idx) < 2: continue
    for i in idx:
        rest = [j for j in idx if j != i and lab[j] == g]
        if not rest: continue
        c = X[rest].mean(0); c /= np.linalg.norm(c)
        if float(X[i] @ c) < P["split_cos"]: lab[i] = nxt; nxt += 1

def why(u, cands, fam):
    """Plain-language reason a candidate scored the way it did (faces are counted, not recognised)."""
    p = u["parts"]; r = []
    if p.get("recognised"):
        fm = p.get("family") or []
        if len(fm) >= fam: r.append(f"all {fam} of you recognised")
        elif fm: r.append(f"{len(fm)} of {fam} recognised ({', '.join(fm)})")
        elif p["faces"]: r.append(f"{p['faces']} face{'s' if p['faces'] > 1 else ''}, none recognised as family")
        else: r.append("no faces (scenery)")
    elif p["all_family"]: r.append(f"{p['faces']} faces, enough for all {fam} of you")
    elif p["faces"]: r.append(f"{p['faces']} face{'s' if p['faces'] > 1 else ''} in the shot")
    else: r.append("no faces found (scenery)")
    if p["sharp"] >= max(c["parts"]["sharp"] for c in cands) - 1e-6: r.append("sharpest of the candidates")
    elif p["sharp"] >= 0.6: r.append("sharp")
    elif p["sharp"] < 0.3: r.append("a bit blurry")
    r.append("good light" if p["light"] >= 0.7 else "OK light" if p["light"] >= 0.45 else "dark or too bright")
    return ", ".join(r)

# 5) inside each group: drop look-alikes (phash), rank by quality, keep the best
groups = []
for g in sorted(set(lab), key=lambda g: min(clock[lab == g])):
    mem = [it for k, l in zip(keys, lab) if l == g for it in segs[k]]
    smax = max(1.0, max(m["sharp"] for m in mem)); fam = max(1, int(P["family"]))
    for m in mem:
        nf = m.get("faces2", m["faces"]); sh = min(1, m["sharp"] / smax)
        fm = m.get("family") if FAM else None
        n_hit = len(fm) if fm is not None else nf
        fs = min(1, n_hit / fam)
        m["parts"] = dict(sharp=round(sh, 2), light=round(m["light"], 2), faces=nf, face_score=round(fs, 2),
                          family=fm, recognised=fm is not None, all_family=n_hit >= fam)
        m["score"] = 0.35 * sh + 0.15 * m["light"] + 0.4 * fs + (0.1 if n_hit >= fam else 0)
    mem.sort(key=lambda m: -m["score"])
    uniq = []
    for m in mem:
        if all(m["phash"] - u["phash"] > P["phash"] and float(m["emb"] @ u["emb"]) < P["dedupe_cos"] for u in uniq): uniq.append(m)
    hh = int(min(m["clock"] for m in mem)); groups.append(dict(
        group=len(groups) + 1, start=f"{hh//3600:02d}:{hh%3600//60:02d}", frames=len(mem), distinct=len(uniq),
        segments=len({m['seg'] for m in mem}), sources=sorted({m["src"] for m in mem}),
        best=[dict(src=u["src"], kind=u["kind"], t=round(u["t"], 2), clock=int(u["clock"]), score=round(u["score"], 3),
                   faces=u["parts"]["faces"], parts=u["parts"], why=why(u, uniq[:6], fam)) for u in uniq[:6]],
        _imgs=[u["img"] for u in uniq[:6]], _embs=[m["emb"] for m in mem]))


# 6) name each group: closest travel moment by SigLIP 2 text embedding (zero-shot)
LABELS = [("airport", "an airport terminal", "travel"), ("plane", "people sitting inside an airplane cabin", "travel"),
          ("window view", "the view from an airplane window", "travel"), ("car ride", "people inside a car", "travel"),
          ("arrival", "a family arriving outside an airport building", "arrive"), ("hotel", "a hotel lobby", "arrive"), ("resort walk", "a path through a tropical resort garden", "explore"),
          ("pool", "a swimming pool", "beach"), ("beach", "a sandy beach by the ocean", "beach"),
          ("sandcastles", "a child playing with sand toys on a beach", "beach"), ("waves", "people standing in ocean waves", "beach"),
          ("breakfast", "breakfast food on a table", "breakfast"), ("lunch", "people eating lunch at a restaurant", "lunch"),
          ("dinner", "people having dinner at a restaurant table", "dinner"), ("live music", "a band playing live music on a stage at night", "activity"),
          ("dance night", "people dancing at a colorful night party", "activity"), ("selfie", "a close-up selfie of people smiling", "explore"),
          ("sunset", "a sunset over the sea", "sunset"), ("games", "kids playing giant outdoor games", "activity"),
          ("animal show", "a crowd watching a dolphin or orca show in a stadium pool", "activity"),
          ("aquarium", "fish, sea turtles or sharks in an aquarium tank", "explore"),
          ("theme park", "a busy theme park walkway with crowds", "explore"),
          ("ride", "a roller coaster or theme park ride", "activity"),
          ("food", "a close-up of food or a food stand menu", "lunch"),
          ("shopping", "a souvenir shop or market stalls", "explore"),
          ("city walk", "people walking on a city street", "explore"),
          ("museum", "people looking at exhibits in a museum", "explore"),
          ("hike", "a forest trail or mountain view", "explore"),
          ("stage show", "performers in costumes on an outdoor stage or parade in daylight", "activity"),
          ("park walk", "a sunny park path with trees and a pond", "explore")]
TXT = f"{HERE}/models/siglip2_text_q.onnx"
if USE_SIGLIP and os.path.exists(TXT) and groups:
    prog(stage="naming groups")
    from tokenizers import Tokenizer
    tk = Tokenizer.from_file(f"{HERE}/models/siglip2_tokenizer.json")
    ts = ort.InferenceSession(TXT, providers=["CPUExecutionProvider"])
    ids = np.array([tk.encode(f"a photo of {d}.".lower()).ids[:64] for _, d, _ in LABELS], dtype=np.int64)
    T = ts.run(["pooler_output"], {"input_ids": ids})[0]; T /= np.linalg.norm(T, axis=1, keepdims=True)
    for g in groups:
        v = np.mean(g.pop("_embs"), 0); v /= np.linalg.norm(v)
        sc = T @ v; o = np.argsort(-sc)
        g["name"], g["step"] = LABELS[o[0]][0], LABELS[o[0]][2]
        g["also"] = [LABELS[k][0] for k in o[1:3]]
else:
    for g in groups: g.pop("_embs", None)

os.makedirs(f"{OUT}/thumbs", exist_ok=True)
for g in groups:
    for k, im in enumerate(g["_imgs"]):
        cv2.imwrite(f"{OUT}/thumbs/g{g['group']}_{k}.jpg", cv2.resize(im, (int(im.shape[1] * 220 / im.shape[0]), 220)), [cv2.IMWRITE_JPEG_QUALITY, 82])

# contact sheet: one row per group
TH = 150
rows = []
for g in groups:
    tiles = [cv2.resize(im, (int(im.shape[1] * TH / im.shape[0]), TH)) for im in g.pop("_imgs")]
    label = np.full((TH, 170, 3), 30, np.uint8)
    for j, s in enumerate([f"{g['group']}. {g.get('name', 'Group')}", g["start"], f"{g['frames']} frames", f"{g['distinct']} distinct", f"{len(g['sources'])} file(s)"]):
        cv2.putText(label, s, (8, 26 + j * 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6 if j else 0.7, (255, 255, 255), 1 + (j == 0), cv2.LINE_AA)
    rows.append(np.hstack([label] + tiles))
Wmax = max(r.shape[1] for r in rows)
sheet = np.vstack([np.hstack([r, np.zeros((TH, Wmax - r.shape[1], 3), np.uint8)]) for r in rows])
cv2.imwrite(f"{OUT}/groups_sheet.jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
json.dump(dict(stats=stats, params=P, people=people, family_set=bool(FAM), groups=groups, videos_dir=os.path.abspath(VDIR), photos_dir=os.path.abspath(PDIR) if PDIR != "-" else None), open(f"{OUT}/groups.json", "w"), indent=1)
print(json.dumps(stats)); print("groups:", len(groups), [(g["group"], g["start"], g["frames"], g["distinct"]) for g in groups])
prog(stage="done", groups=len(groups), group_list=[dict(group=g['group'], name=g.get('name'), step=g.get('step'), start=g['start'], frames=g['frames'], distinct=g['distinct']) for g in groups])
