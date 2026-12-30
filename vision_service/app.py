import io
import os
from pathlib import Path
import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, File, UploadFile
from PIL import Image, ImageOps

app = FastAPI(title="JND Studio Lightweight ONNX Vision Engine")

MODELS_DIR = Path(__file__).resolve().parent / "models"
DINOV2_PATH = Path(os.environ.get("DINOV2_ONNX", MODELS_DIR / "dinov2_small_int8.onnx"))
if not DINOV2_PATH.exists():
    DINOV2_PATH = MODELS_DIR / "dinov2_small.onnx"
U2NET_PATH = Path(os.environ.get("U2NET_ONNX", MODELS_DIR / "u2netp.onnx"))

dino_sess = ort.InferenceSession(str(DINOV2_PATH), providers=["CPUExecutionProvider"])
u2net_sess = ort.InferenceSession(str(U2NET_PATH), providers=["CPUExecutionProvider"])

MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def _preprocess_batch(images: list[Image.Image], size: int) -> np.ndarray:
    batch = []
    for im in images:
        resized = im.convert("RGB").resize((size, size), Image.Resampling.BICUBIC)
        arr = (np.asarray(resized, dtype=np.float32) / 255.0 - MEAN) / STD
        batch.append(np.transpose(arr, (2, 0, 1)))
    return np.stack(batch, axis=0).astype(np.float32)


def _remove_bg_white(img: Image.Image) -> Image.Image:
    oriented = ImageOps.exif_transpose(img).convert("RGB")
    oriented.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    try:
        inp = _preprocess_batch([oriented], 320)
        in_name = u2net_sess.get_inputs()[0].name
        pred = u2net_sess.run(None, {in_name: inp})[0][0, 0]
        pmin, pmax = float(pred.min()), float(pred.max())
        if pmax > pmin:
            norm = ((pred - pmin) / (pmax - pmin) * 255.0).astype(np.uint8)
        else:
            norm = np.zeros_like(pred, dtype=np.uint8)
        mask_img = Image.fromarray(norm, mode="L").resize(oriented.size, Image.Resampling.BILINEAR)
        mask_arr = np.asarray(mask_img)
        ys, xs = np.where(mask_arr > 45)
        if len(xs) > 50 and len(ys) > 50:
            bg = Image.new("RGBA", oriented.size, (255, 255, 255, 255))
            fg = oriented.convert("RGBA")
            fg.putalpha(mask_img)
            comp = Image.alpha_composite(bg, fg).convert("RGB")
            pad = max(8, int(0.05 * max(xs.max() - xs.min(), ys.max() - ys.min())))
            x0 = max(0, int(xs.min()) - pad)
            y0 = max(0, int(ys.min()) - pad)
            x1 = min(comp.width, int(xs.max()) + pad + 1)
            y1 = min(comp.height, int(ys.max()) + pad + 1)
            cropped = comp.crop((x0, y0, x1, y1))
        else:
            cropped = oriented
    except Exception:
        cropped = oriented

    side = max(cropped.width, cropped.height)
    square = Image.new("RGB", (side, side), (255, 255, 255))
    square.paste(cropped, ((side - cropped.width) // 2, (side - cropped.height) // 2))
    return square


def _center_link_crop(square_img: Image.Image) -> Image.Image:
    w, h = square_img.size
    arr = np.asarray(square_img)
    mask = np.any(arr < 238, axis=2)
    ys, xs = np.where(mask)
    if len(xs) > 20 and len(ys) > 20:
        cx = int((xs.min() + xs.max()) / 2)
        cy = int((ys.min() + ys.max()) / 2)
        span = max(64, int(min(xs.max() - xs.min(), ys.max() - ys.min()) * 1.15))
        span = min(span, int(min(w, h) * 0.55))
        half = span // 2
        x0 = max(0, min(w - span, cx - half))
        y0 = max(0, min(h - span, cy - half))
        return square_img.crop((x0, y0, x0 + span, y0 + span))
    s = int(min(w, h) * 0.45)
    return square_img.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2))


def _embed_batch(images: list[Image.Image]) -> list[list[float]]:
    inp = _preprocess_batch(images, 224)
    in_name = dino_sess.get_inputs()[0].name
    out = dino_sess.run(None, {in_name: inp})[0]
    cls_emb = out[:, 0, :]
    norms = np.linalg.norm(cls_emb, axis=1, keepdims=True)
    norms = np.maximum(norms, 1e-12)
    return (cls_emb / norms).tolist()


@app.get("/health")
def health():
    return {"status": "ok", "model": DINOV2_PATH.name}


@app.post("/embed-catalog")
async def embed_catalog(file: UploadFile = File(...)):
    raw = await file.read()
    with Image.open(io.BytesIO(raw)) as im:
        sq = _remove_bg_white(im)
        link = _center_link_crop(sq)
    vecs = _embed_batch([sq, link])
    return {"emb_full": vecs[0], "emb_link": vecs[1]}


@app.post("/embed-query")
async def embed_query(file: UploadFile = File(...)):
    raw = await file.read()
    with Image.open(io.BytesIO(raw)) as im:
        sq0 = _remove_bg_white(im)
        sq90 = sq0.rotate(90, expand=True)
        link0 = _center_link_crop(sq0)
        link90 = link0.rotate(90, expand=True)
    vecs = _embed_batch([sq0, sq90, link0, link90])
    return {"views": vecs}
