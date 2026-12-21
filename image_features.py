"""Image optimization (WebP + original), perceptual hashing, similarity, and QR/Barcode tags."""
import io
import json
from pathlib import Path

import barcode
import imagehash
import numpy as np
import qrcode
from barcode.writer import ImageWriter
from PIL import Image, ImageOps
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors


def _crop_foreground(rgb: Image.Image) -> Image.Image:
    """Isolate the central jewellery subject from any background colour/table/pad."""
    small = rgb.resize((160, 160), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    border = np.concatenate(
        [arr[:8, :, :].reshape(-1, 3), arr[-8:, :, :].reshape(-1, 3), arr[:, :8, :].reshape(-1, 3), arr[:, -8:, :].reshape(-1, 3)],
        axis=0,
    )
    bg_med = np.median(border, axis=0)
    dist = np.linalg.norm(arr - bg_med, axis=2)
    mask = dist > max(22.0, float(np.percentile(dist, 55)))
    ys, xs = np.where(mask)
    if len(xs) < 40:
        return rgb
    w, h = rgb.size
    x1 = max(0, int((xs.min() / 160.0 - 0.04) * w))
    y1 = max(0, int((ys.min() / 160.0 - 0.04) * h))
    x2 = min(w, int((xs.max() / 160.0 + 0.04) * w))
    y2 = min(h, int((ys.max() / 160.0 + 0.04) * h))
    if (x2 - x1) < w * 0.15 or (y2 - y1) < h * 0.15:
        return rgb
    return rgb.crop((x1, y1, x2, y2))


def _pad_on_white(img: Image.Image) -> Image.Image:
    """Place cropped jewellery subject on a clean white square canvas matching studio renders."""
    w, h = img.size
    side = max(w, h)
    pad = max(8, int(side * 0.08))
    canvas = Image.new("RGB", (side + pad * 2, side + pad * 2), (255, 255, 255))
    canvas.paste(img, (pad + (side - w) // 2, pad + (side - h) // 2))
    return canvas


def _extract_jewellery_band(rgb: Image.Image) -> Image.Image:
    """Strip top/bottom text label margins (typical on CAD renders) and crop tightly to the jewellery."""
    w, h = rgb.size
    band = rgb.crop((0, int(h * 0.14), w, int(h * 0.86))) if h >= 80 else rgb
    return _pad_on_white(_crop_foreground(band))


def compute_query_signatures(img: Image.Image) -> list[tuple[str, str, str]]:
    """Generate signatures across text-stripped jewellery band, foreground, multi-crop, rotated, and mirrored views."""
    rgb = ImageOps.exif_transpose(img).convert("RGB")
    fg = _crop_foreground(rgb)
    fg_white = _pad_on_white(fg)
    band_white = _extract_jewellery_band(rgb)
    w, h = rgb.size
    center65 = _pad_on_white(rgb.crop((int(w * 0.17), int(h * 0.17), int(w * 0.83), int(h * 0.83))))
    center50 = _pad_on_white(rgb.crop((int(w * 0.25), int(h * 0.25), int(w * 0.75), int(h * 0.75))))
    views = [
        band_white,
        fg_white,
        fg,
        center65,
        center50,
        rgb,
        ImageOps.mirror(band_white),
        band_white.rotate(90, expand=True, fillcolor=(255, 255, 255)),
        band_white.rotate(180, expand=True, fillcolor=(255, 255, 255)),
        band_white.rotate(270, expand=True, fillcolor=(255, 255, 255)),
        band_white.rotate(10, expand=False, fillcolor=(255, 255, 255)),
        band_white.rotate(-10, expand=False, fillcolor=(255, 255, 255)),
    ]
    return [compute_image_signature(v) for v in views]


def compute_image_signature(img: Image.Image) -> tuple[str, str, str]:
    """Compute (phash_hex, dhash_hex, 64-dim foreground-masked HSV + 4x4 edge-structure vector)."""
    rgb = img.convert("RGB")
    fg_focus = _extract_jewellery_band(rgb)
    p_hex = str(imagehash.phash(fg_focus))
    d_hex = str(imagehash.dhash(fg_focus))

    # 48-dim background-masked HSV histogram (ignores pure white/light-grey studio background)
    small_rgb = fg_focus.resize((96, 96), Image.Resampling.BILINEAR)
    rgb_arr = np.asarray(small_rgb, dtype=np.uint8)
    hsv_arr = np.asarray(small_rgb.convert("HSV"), dtype=np.uint8)
    fg_mask = ~((rgb_arr[:, :, 0] > 232) & (rgb_arr[:, :, 1] > 232) & (rgb_arr[:, :, 2] > 232))
    if int(fg_mask.sum()) < 40:
        fg_mask = np.ones((96, 96), dtype=bool)

    h_bins = np.histogram(hsv_arr[:, :, 0][fg_mask], bins=16, range=(0, 256))[0].astype(np.float32)
    s_bins = np.histogram(hsv_arr[:, :, 1][fg_mask], bins=16, range=(0, 256))[0].astype(np.float32)
    v_bins = np.histogram(hsv_arr[:, :, 2][fg_mask], bins=16, range=(0, 256))[0].astype(np.float32)

    # 16-dim 4x4 spatial edge-energy descriptor capturing chain/bracelet link pattern geometry
    gray = np.asarray(small_rgb.convert("L"), dtype=np.float32)
    gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    grad = gx + gy
    edge_grid = grad.reshape(4, 24, 4, 24).mean(axis=(1, 3)).reshape(16).astype(np.float32)

    vec = np.concatenate([h_bins, s_bins, v_bins, edge_grid])
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec = vec / norm
    vec_json = json.dumps([round(float(x), 4) for x in vec])
    return p_hex, d_hex, vec_json


def score_similarity(
    query_phash: str,
    query_dhash: str,
    query_vec_json: str,
    cand_phash: str,
    cand_dhash: str,
    cand_vec_json: str,
) -> tuple[bool, float]:
    """Return (is_exact_match, similarity_score_0_to_100)."""
    if not cand_phash or not query_phash:
        return False, 0.0
    try:
        p_dist = imagehash.hex_to_hash(query_phash) - imagehash.hex_to_hash(cand_phash)
        d_dist = imagehash.hex_to_hash(query_dhash) - imagehash.hex_to_hash(cand_dhash) if cand_dhash else p_dist
    except Exception:
        return False, 0.0

    avg_dist = (p_dist + d_dist) / 2.0
    hash_sim = max(0.0, 1.0 - (avg_dist / 32.0))

    vec_sim = 0.0
    if query_vec_json and cand_vec_json:
        try:
            q_vec = np.array(json.loads(query_vec_json), dtype=np.float32)
            c_vec = np.array(json.loads(cand_vec_json), dtype=np.float32)
            if q_vec.shape == c_vec.shape:
                vec_sim = float(np.clip(np.dot(q_vec, c_vec), 0.0, 1.0))
        except Exception:
            vec_sim = 0.0

    combined = round((0.65 * hash_sim + 0.35 * vec_sim) * 100.0, 1)
    is_exact = p_dist <= 8 or avg_dist <= 8.5 or (avg_dist <= 11.0 and combined >= 72.0)
    return is_exact, combined


def process_design_images(
    raw_bytes: bytes,
    orig_ext: str,
    orig_dest: Path,
    webp_dest: Path,
    thumb_dest: Path,
    jpeg_dest: Path,
) -> tuple[str, str, str]:
    """Save original image + sharp WebP (1200px) + thumb WebP (480px) + JPEG fallback."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.verify()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        if (img.format or "").upper() not in {"PNG", "JPEG", "WEBP"}:
            raise ValueError("Invalid image content. Allowed: PNG, JPG, WEBP.")
        # Save high-quality original bytes for admin
        orig_dest.write_bytes(raw_bytes)

        oriented = ImageOps.exif_transpose(img)
        if oriented.mode in ("RGBA", "LA") or (oriented.mode == "P" and "transparency" in oriented.info):
            bg = Image.new("RGB", oriented.size, (255, 255, 255))
            rgba = oriented.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        elif oriented.mode != "RGB":
            rgb = oriented.convert("RGB")
        else:
            rgb = oriented.copy()

        # Pre-shrink oversized photos/renders before hashing & resizing to keep peak RAM tiny (<20 MB)
        rgb.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        sig = compute_image_signature(rgb)

        # Zoom tightly onto the product and convert to a clean 1:1 white square
        square_rgb = _pad_on_white(_crop_foreground(rgb))

        # Sharp 1200x1200 square display WebP + JPEG fallback
        display_img = square_rgb.copy()
        display_img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        display_img.save(webp_dest, format="WEBP", quality=90, method=4)
        display_img.save(jpeg_dest, format="JPEG", quality=90, optimize=True)

        # Crisp 480x480 square grid thumbnail WebP
        thumb_img = square_rgb.copy()
        thumb_img.thumbnail((480, 480), Image.Resampling.LANCZOS)
        thumb_img.save(thumb_dest, format="WEBP", quality=88, method=4)

        return sig


def generate_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(version=1, box_size=8, border=1)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_barcode_png(code: str) -> bytes:
    code128 = barcode.get("code128", code, writer=ImageWriter())
    buf = io.BytesIO()
    code128.write(buf, options={"module_width": 0.28, "module_height": 7.0, "font_size": 7, "text_distance": 2.5, "quiet_zone": 2.0})
    return buf.getvalue()


def generate_tags_pdf(tags: list[dict], base_url: str, shop_name: str) -> bytes:
    """Generate printable A4 sheet of jewellery tags (QR + Code128 Barcode + Code + Weight/Karat)."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=10 * mm, bottomMargin=10 * mm)
    styles = getSampleStyleSheet()
    code_style = ParagraphStyle("TagCode", parent=styles["Normal"], fontSize=9, leading=11, fontName="Helvetica-Bold")
    meta_style = ParagraphStyle("TagMeta", parent=styles["Normal"], fontSize=7.5, leading=9.5, textColor=colors.HexColor("#444444"))

    cells = []
    for tag in tags:
        scan_url = f"{base_url.rstrip('/')}/d/{tag['code']}"
        qr_img = RLImage(io.BytesIO(generate_qr_png(scan_url)), width=18 * mm, height=18 * mm)
        bar_img = RLImage(io.BytesIO(generate_barcode_png(tag["code"])), width=38 * mm, height=12 * mm)

        weight_txt = f"{tag['weight_grams']:.2f} g · {tag['width_mm']:.2f} mm"
        karat_txt = f" · {tag['tag_notes']}" if tag.get("tag_notes") else ""
        info = [
            Paragraph(f"{shop_name}", meta_style),
            Paragraph(f"{tag['code']} — {tag['name'][:22]}", code_style),
            Paragraph(f"{weight_txt}{karat_txt}", meta_style),
            bar_img,
        ]
        inner = Table([[qr_img, info]], colWidths=[20 * mm, 42 * mm])
        inner.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 2), ("RIGHTPADDING", (0, 0), (-1, -1), 2)]))
        cells.append(inner)

    # 3 tags per row on A4
    rows = []
    for i in range(0, len(cells), 3):
        row = cells[i : i + 3]
        while len(row) < 3:
            row.append("")
        rows.append(row)

    grid = Table(rows, colWidths=[63 * mm, 63 * mm, 63 * mm])
    grid.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cccccc")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    doc.build([grid])
    return buf.getvalue()
