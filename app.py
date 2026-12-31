import functools
import gc
import io
import json
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, urlparse

import pyotp
import requests
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from PIL import Image, ImageOps
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from backup_manager import build_full_backup_zip, run_versioned_backups
from cloud_backends import GDriveStorage, PostgresDBWrapper, init_postgres_db
from image_features import (
    compute_image_signature,
    compute_query_signatures,
    generate_qr_png,
    generate_tags_pdf,
    process_design_images,
    score_similarity,
)

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_STL_EXTENSIONS = {".stl"}
MAX_IMAGE_DIMENSION = 1200
MAX_REMARK_LENGTH = 500
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 5
KARAT_OPTIONS = ("14K", "18K", "22K", "24K")


def _load_or_create_secret_key(data_dir: Path) -> str:
    """Load the persistent secret key from DATA_DIR or generate one with 0600 permissions."""
    secret_path = data_dir / "secret_key"
    if secret_path.exists():
        key = secret_path.read_text(encoding="utf-8").strip()
        if key:
            return key
    key = secrets.token_hex(32)
    secret_path.write_text(key, encoding="utf-8")
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    return key


def is_safe_redirect_url(target: str | None) -> bool:
    """Allow only local relative paths (e.g., /designs) for post-login redirects."""
    if not target or not isinstance(target, str):
        return False
    if not target.startswith("/") or target.startswith("//") or target.startswith("/\\"):
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == ""


def process_image_bytes(raw_bytes: bytes, ext: str, dest_path: Path) -> None:
    """Validate image bytes (PNG/JPG/WEBP) and save a resized JPEG (max 1200px)."""
    if ext.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Invalid image format. Allowed: PNG, JPG, JPEG, WEBP.")
    if not raw_bytes:
        raise ValueError("Uploaded image file is empty.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if (img.format or "").upper() not in {"PNG", "JPEG", "WEBP"}:
                raise ValueError("Invalid image content. Allowed: PNG, JPG, WEBP.")
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                background = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                background.paste(rgba, mask=rgba.split()[3])
                img = background
            elif img.mode != "RGB":
                img = img.convert("RGB")

            img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.Resampling.LANCZOS)
            img.save(dest_path, format="JPEG", quality=90, optimize=True)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not process image file. Please upload a valid PNG, JPG, or WEBP.") from exc


def validate_and_process_image(file_storage, dest_path: Path) -> None:
    """Validate an uploaded image (PNG/JPG/WEBP) and save a resized JPEG (max 1200px)."""
    if not file_storage or not file_storage.filename:
        raise ValueError("Design image is required.")
    ext = Path(file_storage.filename).suffix.lower()
    process_image_bytes(file_storage.read(), ext, dest_path)


def _validate_stl_bytes(data: bytes, original_name: str) -> str:
    """Validate STL bytes (ASCII or binary) and return sanitized original filename."""
    safe_name = secure_filename(original_name)
    if not safe_name or Path(safe_name).suffix.lower() not in ALLOWED_STL_EXTENSIONS:
        raise ValueError("Invalid STL file. Only .stl files are allowed.")
    if not data:
        raise ValueError("Uploaded STL file is empty.")

    bad_prefixes = (b"\x89PNG", b"\xff\xd8\xff", b"%PDF", b"PK\x03\x04", b"GIF8", b"<!DOCTYPE", b"<html", b"MZ")
    if any(data.startswith(prefix) for prefix in bad_prefixes):
        raise ValueError("Invalid STL file content.")

    is_ascii = data.lstrip()[:6].lower().startswith(b"solid ")
    is_valid_binary = False
    if len(data) >= 84:
        tri_count = struct.unpack("<I", data[80:84])[0]
        if 84 + tri_count * 50 == len(data):
            is_valid_binary = True

    if not is_ascii and not is_valid_binary:
        raise ValueError("Invalid STL file structure. Upload a valid ASCII or binary .stl file.")

    return safe_name


def save_stl_bytes(data: bytes, original_name: str, dest_path: Path) -> str:
    """Validate STL bytes (ASCII or binary) and save outside public folders."""
    safe_name = _validate_stl_bytes(data, original_name)
    dest_path.write_bytes(data)
    return safe_name


def validate_and_save_stl(file_storage, dest_path: Path) -> str:
    """Validate an uploaded .stl file (ASCII or binary) and save it outside public folders."""
    if not file_storage or not file_storage.filename:
        raise ValueError("STL file is required.")
    return save_stl_bytes(file_storage.read(), file_storage.filename, dest_path)


def parse_design_folder_name(
    folder_name: str, extra_texts: list[str] | None = None
) -> tuple[str, float, float]:
    """Extract (name, weight_grams, width_mm) from folder_name or ancestor/sibling metadata."""
    cleaned = folder_name.strip()
    if not cleaned:
        raise ValueError("Empty folder name.")

    candidates = [cleaned] + [t for t in (extra_texts or []) if t]
    width = None
    weight = None

    for text in candidates:
        if width is None:
            m = re.search(r"(\d+(?:\.\d+)?)\s*mm\b", text, flags=re.IGNORECASE)
            if m:
                width = float(m.group(1))
        if weight is None:
            m = re.search(
                r"(\d+(?:\.\d+)?)\s*(?:grms?|gms?|grams?|g)\b",
                text,
                flags=re.IGNORECASE,
            )
            if m:
                weight = float(m.group(1))
        if width is not None and weight is not None:
            break

    if weight is None:
        raise ValueError("Weight (e.g. '8 gm' or '10 GRM') not found in folder name or parent folders.")
    if width is None:
        raise ValueError("Width (e.g. '7 mm' or '10mm') not found in folder name or parent PDF.")
    if weight <= 0 or width <= 0:
        raise ValueError("Weight and width must be greater than 0.")

    return cleaned, weight, width


def _parse_optional_float(raw: str | None, field_label: str) -> float | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{field_label} must be a valid number.") from exc
    if val < 0:
        raise ValueError(f"{field_label} cannot be negative.")
    return val


def _remove_file_quietly(path: Path | None) -> None:
    if path and path.exists():
        try:
            path.unlink()
        except OSError:
            pass


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)

    default_data_dir = (
        Path("/tmp/jnd_data")
        if os.environ.get("VERCEL")
        else Path(__file__).resolve().parent / "data"
    )
    data_dir = Path(
        (test_config or {}).get("DATA_DIR")
        or os.environ.get("DATA_DIR")
        or default_data_dir
    ).resolve()
    images_dir = Path(
        (test_config or {}).get("IMAGES_DIR")
        or os.environ.get("IMAGES_DIR")
        or (data_dir / "images")
    ).resolve()
    stl_dir = Path(
        (test_config or {}).get("STL_DIR")
        or os.environ.get("STL_DIR")
        or (data_dir / "stl")
    ).resolve()
    backups_dir = Path(
        (test_config or {}).get("BACKUPS_DIR")
        or os.environ.get("BACKUPS_DIR")
        or (data_dir / "backups")
    ).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    stl_dir.mkdir(parents=True, exist_ok=True)
    backups_dir.mkdir(parents=True, exist_ok=True)

    raw_password = (
        (test_config or {}).get("ADMIN_PASSWORD")
        if test_config and "ADMIN_PASSWORD" in test_config
        else os.environ.get("ADMIN_PASSWORD", "")
    )
    if not raw_password:
        raise RuntimeError("ADMIN_PASSWORD environment variable must be set.")

    https_enabled = (
        str((test_config or {}).get("HTTPS", os.environ.get("HTTPS", "0"))) == "1"
    )
    business_name = (
        (test_config or {}).get("BUSINESS_NAME")
        or os.environ.get("BUSINESS_NAME")
        or "JND Studio"
    )
    secret_key = (
        (test_config or {}).get("SECRET_KEY")
        or os.environ.get("SECRET_KEY")
        or _load_or_create_secret_key(data_dir)
    )
    database_url = (
        (test_config or {}).get("DATABASE_URL")
        or os.environ.get("DATABASE_URL", "")
    ).strip()

    gd_client_id = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    gd_client_secret = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    gd_refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    gdrive = None
    if not (test_config and test_config.get("TESTING")) and gd_client_id and gd_client_secret and gd_refresh_token:
        gdrive = GDriveStorage(gd_client_id, gd_client_secret, gd_refresh_token)

    app.config.update(
        SECRET_KEY=secret_key,
        DATA_DIR=str(data_dir),
        IMAGES_DIR=str(images_dir),
        STL_DIR=str(stl_dir),
        BACKUPS_DIR=str(backups_dir),
        DB_PATH=str(data_dir / "catalog.db"),
        DATABASE_URL=database_url,
        BUSINESS_NAME=business_name,
        ADMIN_PASSWORD_HASH=generate_password_hash(raw_password),
        ADMIN_TOTP_SECRET=os.environ.get("ADMIN_TOTP_SECRET", "").strip(),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=https_enabled,
    )
    if test_config:
        for k, v in test_config.items():
            if k not in {"ADMIN_PASSWORD", "DATA_DIR", "HTTPS"}:
                app.config[k] = v

    # In-memory rate limit buckets: {bucket_key: [timestamps]}
    rate_buckets: dict[str, list[float]] = {}

    def _check_rate_limit(bucket: str, limit: int = LOGIN_MAX_ATTEMPTS, window: int = LOGIN_WINDOW_SECONDS) -> int:
        ip = request.remote_addr or "unknown"
        key = f"{bucket}:{ip}"
        now = time.time()
        attempts = [t for t in rate_buckets.get(key, []) if now - t < window]
        rate_buckets[key] = attempts
        return len(attempts)

    def _record_rate_hit(bucket: str) -> None:
        ip = request.remote_addr or "unknown"
        key = f"{bucket}:{ip}"
        rate_buckets.setdefault(key, []).append(time.time())

    def _clear_rate_bucket(bucket: str) -> None:
        ip = request.remote_addr or "unknown"
        rate_buckets.pop(f"{bucket}:{ip}", None)

    def get_db():
        if "db" not in g:
            if app.config["DATABASE_URL"]:
                g.db = PostgresDBWrapper(app.config["DATABASE_URL"])
            else:
                conn = sqlite3.connect(app.config["DB_PATH"])
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON;")
                g.db = conn
        return g.db

    @app.teardown_appcontext
    def close_db(_exc=None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def _ensure_column(conn, table: str, column: str, definition: str, is_pg: bool) -> None:
        if is_pg:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
        else:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def init_db() -> None:
        is_pg = bool(app.config["DATABASE_URL"])
        if is_pg:
            probe = PostgresDBWrapper(app.config["DATABASE_URL"])
            try:
                has_sub = probe.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = 'designs' AND column_name = 'subcategory'"
                ).fetchone()
                has_karat = probe.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_name = 'order_items' AND column_name = 'karat'"
                ).fetchone()
                has_settings = probe.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_name = 'app_settings'"
                ).fetchone()
                if has_sub and has_karat and has_settings:
                    return
            except Exception:
                pass
            finally:
                probe.close()
            init_postgres_db(app.config["DATABASE_URL"])
            conn = PostgresDBWrapper(app.config["DATABASE_URL"])
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS uploaders (
                    id SERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id SERIAL PRIMARY KEY,
                    actor_role TEXT NOT NULL,
                    actor_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    ip_address TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
                );
                CREATE TABLE IF NOT EXISTS backup_runs (
                    id SERIAL PRIMARY KEY,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    checksum_sha256 TEXT NOT NULL DEFAULT '',
                    file_count INTEGER NOT NULL DEFAULT 0,
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
                );
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.commit()
        else:
            conn = sqlite3.connect(app.config["DB_PATH"])
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS designs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    weight_grams REAL NOT NULL,
                    width_mm REAL NOT NULL,
                    image_filename TEXT NOT NULL,
                    stl_filename TEXT NOT NULL,
                    original_stl_name TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS clients (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                    order_number TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS order_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                    design_id INTEGER NOT NULL REFERENCES designs(id) ON DELETE CASCADE,
                    remark TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS uploaders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_role TEXT NOT NULL,
                    actor_name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    ip_address TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS backup_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    destination TEXT NOT NULL,
                    status TEXT NOT NULL,
                    checksum_sha256 TEXT NOT NULL DEFAULT '',
                    file_count INTEGER NOT NULL DEFAULT 0,
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.commit()

        try:
            _ensure_column(conn, "designs", "code", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "deleted_at", "TEXT DEFAULT NULL", is_pg)
            _ensure_column(conn, "designs", "phash", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "dhash", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "color_vec", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "webp_filename", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "thumb_webp_filename", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "original_image_filename", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "uploaded_by", "TEXT DEFAULT 'admin'", is_pg)
            _ensure_column(conn, "designs", "tag_notes", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "designs", "subcategory", "TEXT DEFAULT ''", is_pg)
            conn.execute(
                "UPDATE designs SET subcategory = 'Cuban' WHERE (subcategory IS NULL OR subcategory = '') "
                "AND (LOWER(name) LIKE ? OR LOWER(name) LIKE ?)",
                ("%brs%", "%bracelet%"),
            )

            _ensure_column(conn, "clients", "deleted_at", "TEXT DEFAULT NULL", is_pg)
            _ensure_column(conn, "clients", "firm_name", "TEXT DEFAULT ''", is_pg)
            _ensure_column(conn, "orders", "deleted_at", "TEXT DEFAULT NULL", is_pg)
            _ensure_column(conn, "orders", "source", "TEXT DEFAULT 'admin'", is_pg)
            _ensure_column(conn, "order_items", "karat", "TEXT DEFAULT ''", is_pg)
            conn.commit()

            # Backfill unique codes & image signatures for existing designs
            missing = conn.execute(
                "SELECT id, code, phash, image_filename FROM designs WHERE code IS NULL OR code = '' OR phash IS NULL OR phash = ''"
            ).fetchall()
            for row in missing:
                did = row["id"] if isinstance(row, dict) else row[0]
                dcode = row["code"] if isinstance(row, dict) else row[1]
                dphash = row["phash"] if isinstance(row, dict) else row[2]
                dimg = row["image_filename"] if isinstance(row, dict) else row[3]

                new_code = dcode or f"JND-{did:04d}"
                if not dphash and dimg:
                    img_path = Path(app.config["IMAGES_DIR"]) / dimg
                    if img_path.exists():
                        try:
                            with Image.open(img_path) as im:
                                p_hex, d_hex, vec_json = compute_image_signature(im)
                            conn.execute(
                                "UPDATE designs SET code = ?, phash = ?, dhash = ?, color_vec = ? WHERE id = ?",
                                (new_code, p_hex, d_hex, vec_json, did),
                            )
                            continue
                        except Exception:
                            pass
                conn.execute("UPDATE designs SET code = ? WHERE id = ?", (new_code, did))
            conn.commit()
        finally:
            conn.close()

    init_db()

    # ------------------------------------------------------------------
    # Media, Audit, 2FA & Notification Helpers
    # ------------------------------------------------------------------
    def _sync_to_cloud(kind: str, filename: str, local_path: Path) -> None:
        if gdrive is not None and filename and local_path.exists():
            mime = "image/webp" if filename.endswith(".webp") else (
                "image/jpeg" if filename.endswith(".jpg") else "application/octet-stream"
            )
            gdrive.save_bytes(kind, filename, local_path.read_bytes(), mime_type=mime)
            if kind == "stl":
                _remove_file_quietly(local_path)

    def _read_media_bytes(kind: str, filename: str) -> bytes | None:
        if not filename:
            return None
        base_dir = Path(app.config["IMAGES_DIR"] if kind == "images" else app.config["STL_DIR"])
        local_path = base_dir / filename
        if local_path.exists():
            return local_path.read_bytes()
        if gdrive is not None:
            data = gdrive.read_bytes(kind, filename)
            if data is not None and kind == "images":
                local_path.write_bytes(data)
            return data
        return None

    def _delete_media(kind: str, filename: str) -> None:
        if not filename:
            return
        base_dir = Path(app.config["IMAGES_DIR"] if kind == "images" else app.config["STL_DIR"])
        _remove_file_quietly(base_dir / filename)
        if gdrive is not None:
            gdrive.delete_file(kind, filename)

    def _audit(action: str, target: str = "", actor_role: str | None = None, actor_name: str | None = None) -> None:
        role = actor_role or session.get("role") or "client"
        name = actor_name or session.get("actor_name") or ("admin" if role == "admin" else "public")
        ip = request.remote_addr or ""
        try:
            db = get_db()
            db.execute(
                "INSERT INTO audit_logs (actor_role, actor_name, action, target, ip_address) VALUES (?, ?, ?, ?, ?)",
                (role, name, action, target[:250], ip),
            )
            db.commit()
        except Exception:
            pass

    def _get_totp_secret() -> str:
        if app.config.get("ADMIN_TOTP_SECRET"):
            return app.config["ADMIN_TOTP_SECRET"]
        row = get_db().execute("SELECT value FROM app_settings WHERE key = 'totp_secret'").fetchone()
        return row["value"] if row and row["value"] else ""

    def _notify_admin_new_order(order_number: str, client_name: str, phone: str, item_count: int) -> None:
        smtp_host = os.environ.get("SMTP_HOST", "").strip()
        smtp_user = os.environ.get("SMTP_USER", "").strip()
        smtp_pass = os.environ.get("SMTP_PASS", "").strip()
        notify_email = os.environ.get("NOTIFY_EMAIL", "").strip()
        if not (smtp_host and smtp_user and smtp_pass and notify_email):
            return

        def _send():
            try:
                msg = EmailMessage()
                msg["Subject"] = f"New Order {order_number} from {client_name}"
                msg["From"] = smtp_user
                msg["To"] = notify_email
                msg.set_content(
                    f"New public order received on {app.config['BUSINESS_NAME']}:\n"
                    f"Order: {order_number}\nClient: {client_name}\nPhone: {phone}\nItems: {item_count}\n"
                )
                with smtplib.SMTP_SSL(smtp_host, int(os.environ.get("SMTP_PORT", "465")), timeout=10) as s:
                    s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def _save_design_bundle(img_bytes: bytes, img_ext: str, stl_entries: list[tuple[str, bytes]]) -> dict:
        """Process original + WebP + thumb + JPEG + image hashes + STL(s) cleanly."""
        uid = uuid.uuid4().hex
        orig_ext = img_ext.lower() if img_ext.lower() in ALLOWED_IMAGE_EXTENSIONS else ".jpg"
        orig_img_name = f"orig_{uid}{orig_ext}"
        webp_name = f"{uid}.webp"
        thumb_name = f"thumb_{uid}.webp"
        jpeg_name = f"{uid}.jpg"

        img_dir = Path(app.config["IMAGES_DIR"])
        created: list[Path] = []
        try:
            p_hex, d_hex, vec_json = process_design_images(
                img_bytes,
                orig_ext,
                img_dir / orig_img_name,
                img_dir / webp_name,
                img_dir / thumb_name,
                img_dir / jpeg_name,
            )
            created.extend([img_dir / orig_img_name, img_dir / webp_name, img_dir / thumb_name, img_dir / jpeg_name])

            stl_dir_p = Path(app.config["STL_DIR"])
            if not stl_entries:
                stl_uuid = ""
                original_stl_name = ""
            elif len(stl_entries) == 1:
                stl_uuid = f"{uid}.stl"
                stl_path = stl_dir_p / stl_uuid
                original_stl_name = save_stl_bytes(stl_entries[0][1], stl_entries[0][0], stl_path)
                created.append(stl_path)
            else:
                stl_uuid = f"{uid}.zip"
                stl_path = stl_dir_p / stl_uuid
                used_arc: set[str] = set()
                with zipfile.ZipFile(stl_path, "w", compression=zipfile.ZIP_DEFLATED) as part_zf:
                    for s_name, s_bytes in stl_entries:
                        safe_part = _validate_stl_bytes(s_bytes, s_name)
                        cand = safe_part
                        idx = 2
                        while cand.lower() in used_arc:
                            cand = f"{Path(safe_part).stem}_{idx}.stl"
                            idx += 1
                        used_arc.add(cand.lower())
                        part_zf.writestr(cand, s_bytes)
                created.append(stl_path)
                original_stl_name = f"{uid}_STL.zip"

            for fname in (orig_img_name, webp_name, thumb_name, jpeg_name):
                _sync_to_cloud("images", fname, img_dir / fname)
            if stl_uuid:
                _sync_to_cloud("stl", stl_uuid, stl_dir_p / stl_uuid)

            return {
                "image_filename": jpeg_name,
                "original_image_filename": orig_img_name,
                "webp_filename": webp_name,
                "thumb_webp_filename": thumb_name,
                "stl_filename": stl_uuid,
                "original_stl_name": original_stl_name,
                "phash": p_hex,
                "dhash": d_hex,
                "color_vec": vec_json,
                "created_files": created,
            }
        except Exception:
            for f in created:
                _remove_file_quietly(f)
            raise

    def _find_duplicate_design(p_hex: str, d_hex: str, vec_json: str, exclude_id: int | None = None):
        rows = get_db().execute(
            "SELECT id, code, name, phash, dhash, color_vec FROM designs WHERE deleted_at IS NULL AND phash != ''"
        ).fetchall()
        for r in rows:
            if exclude_id and r["id"] == exclude_id:
                continue
            is_exact, score = score_similarity(p_hex, d_hex, vec_json, r["phash"], r["dhash"], r["color_vec"])
            if is_exact:
                return {"id": r["id"], "code": r["code"], "name": r["name"], "score": score}
        return None

    def get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    def _get_subcategories() -> list[str]:
        try:
            rows = get_db().execute(
                "SELECT DISTINCT TRIM(subcategory) AS sub FROM designs "
                "WHERE deleted_at IS NULL AND subcategory IS NOT NULL AND TRIM(subcategory) != '' "
                "ORDER BY sub ASC"
            ).fetchall()
            seen: dict[str, str] = {}
            for r in rows:
                for part in (r["sub"] or "").split(","):
                    p = part.strip()
                    if p and p.lower() not in {"ch", "brs", "chain", "chains", "bracelet", "bracelets"}:
                        label = p.upper() if len(p) <= 3 else p.title()
                        seen.setdefault(p.lower(), label)
            return sorted(seen.values(), key=lambda x: x.lower())
        except Exception:
            return []

    @app.context_processor
    def inject_globals() -> dict:
        cart = session.get("cart", [])
        role = session.get("role") or ("admin" if session.get("authenticated") else "client")
        return {
            "csrf_token": get_csrf_token,
            "business_name": app.config["BUSINESS_NAME"],
            "is_authenticated": bool(session.get("authenticated")),
            "current_role": role,
            "cart_count": len(cart),
            "gdrive_enabled": gdrive is not None,
            "available_subcategories": _get_subcategories(),
        }

    @app.before_request
    def csrf_protect() -> None:
        if request.method == "POST":
            session_token = session.get("csrf_token")
            submitted = request.form.get("csrf_token") or request.headers.get("X-CSRFToken")
            if not session_token or not submitted or not secrets.compare_digest(session_token, submitted):
                abort(400, description="Invalid or missing CSRF token.")

    @app.after_request
    def add_security_headers(resp):
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline';",
        )
        if app.config.get("SESSION_COOKIE_SECURE"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith("/static/") or request.path.startswith("/public-image/"):
            resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp

    @app.errorhandler(RequestEntityTooLarge)
    def handle_file_too_large(_err):
        flash("Upload exceeds the 2 GB limit.", "error")
        return redirect(request.referrer or url_for("public_catalog")), 413

    def role_required(*roles: str):
        def decorator(view):
            @functools.wraps(view)
            def wrapped(*args, **kwargs):
                if not session.get("authenticated"):
                    if "uploader" in roles and "admin" not in roles:
                        return redirect(url_for("uploader_login", next=request.full_path.rstrip("?")))
                    return redirect(url_for("login", next=request.full_path.rstrip("?")))
                user_role = session.get("role", "admin")
                if user_role not in roles:
                    abort(403)
                return view(*args, **kwargs)
            return wrapped
        return decorator

    def login_required(view):
        return role_required("admin")(view)

    # ------------------------------------------------------------------
    # Authentication (Admin + 2FA, Uploader)
    # ------------------------------------------------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("authenticated"):
            if session.get("role") == "uploader":
                return redirect(url_for("uploader_upload"))
            return redirect(url_for("designs_list"))

        next_url = request.args.get("next") or request.form.get("next") or ""
        totp_enabled = bool(_get_totp_secret())

        if request.method == "POST":
            if _check_rate_limit("admin_login") >= LOGIN_MAX_ATTEMPTS:
                flash("Too many failed login attempts. Please wait 5 minutes and try again.", "error")
                return render_template("login.html", next_url=next_url, totp_enabled=totp_enabled), 429

            password = request.form.get("password", "")
            otp_code = (request.form.get("otp_code") or "").strip()

            pw_ok = check_password_hash(app.config["ADMIN_PASSWORD_HASH"], password)
            totp_ok = True
            if pw_ok and totp_enabled:
                totp = pyotp.TOTP(_get_totp_secret())
                totp_ok = bool(otp_code and totp.verify(otp_code, valid_window=1))

            if pw_ok and totp_ok:
                _clear_rate_bucket("admin_login")
                csrf_tok = session.get("csrf_token") or secrets.token_urlsafe(32)
                session.clear()
                session["authenticated"] = True
                session["role"] = "admin"
                session["actor_name"] = "admin"
                session["csrf_token"] = csrf_tok
                _audit("admin_login", "success", actor_role="admin", actor_name="admin")
                if is_safe_redirect_url(next_url):
                    return redirect(next_url)
                return redirect(url_for("designs_list"))

            _record_rate_hit("admin_login")
            _audit("admin_login_failed", "invalid password or 2FA", actor_role="admin", actor_name="admin")
            attempts = _check_rate_limit("admin_login")
            remaining = max(0, LOGIN_MAX_ATTEMPTS - attempts)
            if remaining == 0:
                flash("Too many failed login attempts. Please wait 5 minutes and try again.", "error")
                return render_template("login.html", next_url=next_url, totp_enabled=totp_enabled), 429
            msg = "Incorrect 2FA code." if (pw_ok and not totp_ok) else f"Incorrect password. {remaining} attempt(s) remaining."
            flash(msg, "error")
            return render_template("login.html", next_url=next_url, totp_enabled=totp_enabled), 401

        return render_template("login.html", next_url=next_url, totp_enabled=totp_enabled)

    @app.route("/uploader/login", methods=["GET", "POST"])
    def uploader_login():
        if session.get("authenticated") and session.get("role") == "uploader":
            return redirect(url_for("uploader_upload"))

        if request.method == "POST":
            if _check_rate_limit("uploader_login") >= LOGIN_MAX_ATTEMPTS:
                flash("Too many failed login attempts. Please wait 5 minutes.", "error")
                return render_template("uploader_login.html"), 429

            username = (request.form.get("username") or "").strip()
            password = request.form.get("password", "")
            user = get_db().execute(
                "SELECT * FROM uploaders WHERE LOWER(username) = LOWER(?) AND is_active = 1",
                (username,),
            ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                _clear_rate_bucket("uploader_login")
                csrf_tok = session.get("csrf_token") or secrets.token_urlsafe(32)
                session.clear()
                session["authenticated"] = True
                session["role"] = "uploader"
                session["actor_name"] = user["username"]
                session["csrf_token"] = csrf_tok
                _audit("uploader_login", user["username"], actor_role="uploader", actor_name=user["username"])
                return redirect(url_for("uploader_upload"))

            _record_rate_hit("uploader_login")
            flash("Invalid username or password.", "error")
            return render_template("uploader_login.html"), 401

        return render_template("uploader_login.html")

    @app.route("/logout", methods=["POST"])
    @role_required("admin", "uploader")
    def logout():
        role = session.get("role", "admin")
        _audit("logout", role)
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("uploader_login" if role == "uploader" else "login"))

    @app.route("/manifest.json")
    def pwa_manifest():
        return jsonify(
            {
                "name": app.config["BUSINESS_NAME"],
                "short_name": app.config["BUSINESS_NAME"],
                "start_url": "/",
                "display": "standalone",
                "background_color": "#FBF8F3",
                "theme_color": "#A8823C",
                "icons": [
                    {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }
        )

    @app.route("/sw.js")
    def pwa_sw():
        return Response("self.addEventListener('fetch', function(e) {});\n", mimetype="application/javascript")

    # ------------------------------------------------------------------
    # Filtering helper
    # ------------------------------------------------------------------
    def _default_subcategory(name: str, given: str = "") -> str:
        val = (given or "").strip()[:60]
        if val:
            return val
        low = (name or "").lower()
        if "brs" in low or "bracelet" in low:
            return "Cuban"
        return ""

    def _query_filtered_designs(args):
        q = (args.get("q") or "").strip()
        category = (args.get("category") or "").strip().lower()
        if category not in {"ch", "brs"}:
            category = ""
        subcategory = (args.get("subcategory") or "").strip().lower()
        w_min_raw = (args.get("weight_min") or "").strip()
        w_max_raw = (args.get("weight_max") or "").strip()
        width_min_raw = (args.get("width_min") or "").strip()
        width_max_raw = (args.get("width_max") or "").strip()

        clauses = ["deleted_at IS NULL"]
        params = []
        filter_error = None

        if q:
            q_work = q.lower()
            for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(?:grm|gm|grams|gram|g)\b", q_work):
                val = float(m.group(1))
                tol = max(0.5, val * 0.05)
                clauses.append("(weight_grams >= ? AND weight_grams <= ?)")
                params.extend([val - tol, val + tol])
            q_work = re.sub(r"\b(\d+(?:\.\d+)?)\s*(?:grm|gm|grams|gram|g)\b", " ", q_work)

            for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*mm\b", q_work):
                val = float(m.group(1))
                tol = max(0.3, val * 0.05)
                clauses.append("(width_mm >= ? AND width_mm <= ?)")
                params.extend([val - tol, val + tol])
            q_work = re.sub(r"\b(\d+(?:\.\d+)?)\s*mm\b", " ", q_work)

            tokens = [t.strip() for t in re.split(r"\s+", q_work) if t.strip()]
            skip_words = {"22k", "22kt", "gold", "grm", "gm", "gram", "grams", "mm", "broad", "broadness", "width", "weight"}
            for tok in tokens:
                if tok in skip_words:
                    continue
                if tok in {"bracelet", "bracelets"}:
                    clauses.append("(LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(subcategory) LIKE ?)")
                    params.extend(["%brs%", "%bracelet%", "%cuban%"])
                elif tok in {"chain", "chains"}:
                    clauses.append("(LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(subcategory) LIKE ?)")
                    params.extend(["%chain%", "ch %", "ch-%", "%chain%"])
                else:
                    like = f"%{tok}%"
                    clauses.append(
                        "(LOWER(name) LIKE ? OR LOWER(code) LIKE ? OR LOWER(subcategory) LIKE ? "
                        "OR LOWER(tag_notes) LIKE ? OR CAST(weight_grams AS TEXT) LIKE ? OR CAST(width_mm AS TEXT) LIKE ?)"
                    )
                    params.extend([like, like, like, like, like, like])

        cat_clause = None
        cat_params: list[str] = []
        if category == "ch":
            cat_clause = (
                "(LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(subcategory) LIKE ?) "
                "AND LOWER(name) NOT LIKE ? AND LOWER(name) NOT LIKE ?"
            )
            cat_params = ["%chain%", "ch %", "ch-%", "% ch%", "%chain%", "%brs%", "%bracelet%"]
        elif category == "brs":
            cat_clause = "(LOWER(name) LIKE ? OR LOWER(name) LIKE ? OR LOWER(subcategory) LIKE ?)"
            cat_params = ["%brs%", "%bracelet%", "%bracelet%"]

        try:
            w_min = _parse_optional_float(w_min_raw, "Min weight")
            w_max = _parse_optional_float(w_max_raw, "Max weight")
            width_min = _parse_optional_float(width_min_raw, "Min width")
            width_max = _parse_optional_float(width_max_raw, "Max width")
        except ValueError as exc:
            filter_error = str(exc)
            w_min = w_max = width_min = width_max = None

        dim_clauses = ["deleted_at IS NULL"]
        dim_params = []
        if cat_clause:
            dim_clauses.append(cat_clause)
            dim_params.extend(cat_params)
        if subcategory:
            dim_clauses.append(
                "(LOWER(TRIM(subcategory)) = ? OR LOWER(subcategory) LIKE ? OR LOWER(subcategory) LIKE ? OR LOWER(subcategory) LIKE ?)"
            )
            dim_params.extend([subcategory, f"{subcategory},%", f"%, {subcategory}", f"%, {subcategory},%"])
        if w_min is not None:
            dim_clauses.append("weight_grams >= ?")
            dim_params.append(w_min)
        if w_max is not None:
            dim_clauses.append("weight_grams <= ?")
            dim_params.append(w_max)
        if width_min is not None:
            dim_clauses.append("width_mm >= ?")
            dim_params.append(width_min)
        if width_max is not None:
            dim_clauses.append("width_mm <= ?")
            dim_params.append(width_max)

        clauses.extend(dim_clauses[1:])
        params.extend(dim_params)

        if w_min is not None or w_max is not None:
            order_by = " ORDER BY weight_grams ASC, width_mm ASC, id DESC"
        elif width_min is not None or width_max is not None:
            order_by = " ORDER BY width_mm ASC, weight_grams ASC, id DESC"
        else:
            order_by = " ORDER BY id DESC"

        cols = (
            "id, name, code, subcategory, weight_grams, width_mm, "
            "image_filename, webp_filename, thumb_webp_filename, original_stl_name, tag_notes"
        )
        db = get_db()
        sql = f"SELECT {cols} FROM designs WHERE " + " AND ".join(clauses) + order_by
        designs = db.execute(sql, params).fetchall()
        if not designs and q and (dim_params or cat_clause):
            designs = db.execute(
                f"SELECT {cols} FROM designs WHERE " + " AND ".join(dim_clauses) + order_by,
                dim_params,
            ).fetchall()
        filters = {
            "q": q,
            "category": category,
            "subcategory": subcategory,
            "weight_min": w_min_raw,
            "weight_max": w_max_raw,
            "width_min": width_min_raw,
            "width_max": width_max_raw,
        }
        return designs, filters, filter_error

    # ------------------------------------------------------------------
    # Public Client Routes (NO login required)
    # ------------------------------------------------------------------
    @app.route("/public-image/<path:filename>")
    def serve_public_image(filename: str):
        safe = secure_filename(filename)
        if not safe or safe != filename or safe.startswith("orig_"):
            abort(404)
        # Only serve optimized display/thumb images of active (non-deleted) designs
        row = get_db().execute(
            """
            SELECT id FROM designs
            WHERE deleted_at IS NULL
              AND (image_filename = ? OR webp_filename = ? OR thumb_webp_filename = ?)
            """,
            (safe, safe, safe),
        ).fetchone()
        if not row:
            abort(404)
        data = _read_media_bytes("images", safe)
        if data is None:
            abort(404)
        mime = "image/webp" if safe.endswith(".webp") else "image/jpeg"
        resp = send_file(io.BytesIO(data), mimetype=mime, max_age=604800)
        resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
        return resp

    def _paginate_designs(designs, args, per_page: int = 24):
        total_count = len(designs)
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        page = args.get("page", type=int) or 1
        page = max(1, min(total_pages, page))
        start = (page - 1) * per_page
        page_items = designs[start : start + per_page]
        pagination = {
            "page": page,
            "total_pages": total_pages,
            "total_count": total_count,
            "per_page": per_page,
        }
        return page_items, pagination

    @app.route("/")
    def public_catalog():
        all_designs, filters, filter_error = _query_filtered_designs(request.args)
        if filter_error:
            flash(filter_error, "error")
        designs, pagination = _paginate_designs(all_designs, request.args, per_page=24)
        cart_ids = {int(item["design_id"]) for item in session.get("cart", [])}
        return render_template(
            "public_catalog.html",
            designs=designs,
            filters=filters,
            cart_ids=cart_ids,
            pagination=pagination,
        )

    @app.route("/d/<code>")
    def public_design_detail(code: str):
        db = get_db()
        design = db.execute(
            "SELECT * FROM designs WHERE UPPER(code) = UPPER(?) AND deleted_at IS NULL",
            (code.strip(),),
        ).fetchone()
        if not design:
            abort(404)

        all_others = db.execute(
            "SELECT * FROM designs WHERE id != ? AND deleted_at IS NULL",
            (design["id"],),
        ).fetchall()
        scored = []
        for cand in all_others:
            _, sim = score_similarity(
                design["phash"], design["dhash"], design["color_vec"],
                cand["phash"], cand["dhash"], cand["color_vec"],
            )
            scored.append((sim, cand))
        scored.sort(key=lambda x: x[0], reverse=True)
        similar = [{"design": c, "score": s} for s, c in scored[:4]]
        return render_template("public_design_detail.html", design=design, similar=similar)

    @app.route("/scan")
    def public_scan():
        return render_template("scan.html")

    def _vision_url() -> str:
        if app.config.get("TESTING"):
            return ""
        return (os.environ.get("VISION_API_URL") or "https://jnd-vision.vercel.app").strip().rstrip("/")

    def _vision_embed_query(img_bytes: bytes) -> list[list[float]] | None:
        vurl = _vision_url()
        if not vurl:
            return None
        try:
            resp = requests.post(
                f"{vurl}/embed-query",
                files={"file": ("query.jpg", img_bytes, "image/jpeg")},
                timeout=45,
            )
            if resp.status_code == 200:
                return resp.json().get("views")
            app.logger.warning("VISION_API_ERR status=%s body=%s", resp.status_code, resp.text[:200])
        except Exception as exc:
            app.logger.warning("VISION_API_EXC %s", exc)
        return None

    def _vision_store_design_embeddings(design_id: int, img_bytes: bytes) -> None:
        vurl = _vision_url()
        if not vurl or not app.config.get("DATABASE_URL"):
            return
        try:
            resp = requests.post(
                f"{vurl}/embed-catalog",
                files={"file": ("design.jpg", img_bytes, "image/jpeg")},
                timeout=45,
            )
            if resp.status_code == 200:
                data = resp.json()
                ef = data.get("emb_full")
                el = data.get("emb_link")
                if ef and el:
                    ef_str = "[" + ",".join(f"{x:.6f}" for x in ef) + "]"
                    el_str = "[" + ",".join(f"{x:.6f}" for x in el) + "]"
                    db = get_db()
                    db.execute(
                        "UPDATE designs SET emb_full = ?::vector, emb_link = ?::vector WHERE id = ?",
                        (ef_str, el_str, design_id),
                    )
                    db.commit()
        except Exception:
            pass

    @app.route("/search-image", methods=["GET", "POST"])
    def search_by_image():
        exact_matches = []
        similar_matches = []
        if request.method == "POST":
            if _check_rate_limit("search_img", limit=20, window=60) >= 20:
                flash("Too many image searches. Please wait a minute.", "error")
                return render_template("search_image.html", exact_matches=[], similar_matches=[]), 429
            _record_rate_hit("search_img")

            f = request.files.get("image")
            if not f or not f.filename:
                flash("Please upload or snap a photo to search.", "error")
                return render_template("search_image.html", exact_matches=[], similar_matches=[]), 400
            raw = f.read()
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    q_sigs = compute_query_signatures(im)
            except Exception:
                flash("Invalid image file. Please upload a PNG, JPG, or WEBP photo.", "error")
                return render_template("search_image.html", exact_matches=[], similar_matches=[]), 400

            if app.config.get("DATABASE_URL"):
                views = _vision_embed_query(raw)
                if views and len(views) >= 4:
                    v_strs = ["[" + ",".join(f"{x:.6f}" for x in v) + "]" for v in views[:4]]
                    try:
                        vrows = get_db().execute(
                            """
                            SELECT *,
                                   GREATEST(
                                       1 - (emb_full <=> ?::vector),
                                       1 - (emb_full <=> ?::vector),
                                       0.85 * (1 - (emb_link <=> ?::vector)) + 0.15 * (1 - (emb_full <=> ?::vector)),
                                       0.85 * (1 - (emb_link <=> ?::vector)) + 0.15 * (1 - (emb_full <=> ?::vector))
                                   ) AS sim
                            FROM designs
                            WHERE deleted_at IS NULL AND emb_full IS NOT NULL AND emb_link IS NOT NULL
                            ORDER BY sim DESC
                            LIMIT 12
                            """,
                            (v_strs[0], v_strs[1], v_strs[2], v_strs[0], v_strs[3], v_strs[1]),
                        ).fetchall()
                        if vrows:
                            for r in vrows:
                                pct = round(max(0.0, min(100.0, float(r["sim"]) * 100.0)), 1)
                                entry = {"design": r, "score": pct}
                                if float(r["sim"]) >= 0.84:
                                    exact_matches.append(entry)
                                else:
                                    similar_matches.append(entry)
                            similar_matches = similar_matches[:8]
                            return render_template("search_image.html", exact_matches=exact_matches, similar_matches=similar_matches)
                    except Exception as exc:
                        app.logger.warning("PGVECTOR_SEARCH_EXC %s", exc)

            rows = get_db().execute("SELECT * FROM designs WHERE deleted_at IS NULL").fetchall()
            for r in rows:
                best_exact = False
                best_sim = -1.0
                for q_phash, q_dhash, q_vec in q_sigs:
                    is_ex, sim = score_similarity(q_phash, q_dhash, q_vec, r["phash"], r["dhash"], r["color_vec"])
                    if is_ex:
                        best_exact = True
                    if sim > best_sim:
                        best_sim = sim
                entry = {"design": r, "score": best_sim}
                if best_exact:
                    exact_matches.append(entry)
                else:
                    similar_matches.append(entry)

            exact_matches.sort(key=lambda x: x["score"], reverse=True)
            similar_matches.sort(key=lambda x: x["score"], reverse=True)
            similar_matches = similar_matches[:8]

        return render_template("search_image.html", exact_matches=exact_matches, similar_matches=similar_matches)

    @app.route("/cart/add", methods=["POST"])
    def cart_add():
        design_id = request.form.get("design_id", type=int)
        karat = (request.form.get("karat") or "22K").strip()
        if karat not in KARAT_OPTIONS:
            karat = "22K"
        design = get_db().execute(
            "SELECT id, name FROM designs WHERE id = ? AND deleted_at IS NULL",
            (design_id,),
        ).fetchone()
        if not design:
            abort(404)
        cart = list(session.get("cart", []))
        cart.append({"design_id": design["id"], "karat": karat})
        session["cart"] = cart
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True, "cart_count": len(cart), "name": design["name"]})
        flash(f"Added '{design['name']}' to cart.", "success")
        return redirect(request.referrer or url_for("public_catalog"))

    @app.route("/cart/remove/<int:idx>", methods=["POST"])
    def cart_remove(idx: int):
        cart = list(session.get("cart", []))
        if 0 <= idx < len(cart):
            cart.pop(idx)
            session["cart"] = cart
        return redirect(url_for("cart_view"))

    @app.route("/cart")
    def cart_view():
        cart = session.get("cart", [])
        db = get_db()
        items = []
        for idx, entry in enumerate(cart):
            d = db.execute("SELECT * FROM designs WHERE id = ? AND deleted_at IS NULL", (entry["design_id"],)).fetchone()
            if d:
                items.append({"idx": idx, "design": d, "karat": entry.get("karat", "22K")})
        return render_template("cart.html", items=items, karat_options=KARAT_OPTIONS)

    @app.route("/checkout", methods=["POST"])
    def public_checkout():
        if _check_rate_limit("checkout", limit=10, window=300) >= 10:
            flash("Too many order submissions. Please wait a few minutes.", "error")
            return redirect(url_for("cart_view")), 429
        _record_rate_hit("checkout")

        cart = session.get("cart", [])
        if not cart:
            flash("Your cart is empty.", "error")
            return redirect(url_for("public_catalog"))

        name = (request.form.get("name") or "").strip()
        firm_name = (request.form.get("firm_name") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        if not name or not phone:
            flash("Name and phone number are required.", "error")
            return redirect(url_for("cart_view")), 400

        db = get_db()
        cur_c = db.execute(
            "INSERT INTO clients (name, firm_name, phone, notes) VALUES (?, ?, ?, ?)",
            (name, firm_name, phone, "Public order"),
        )
        client_id = cur_c.lastrowid

        temp_num = f"TMP-{uuid.uuid4().hex[:12]}"
        cur_o = db.execute(
            "INSERT INTO orders (client_id, order_number, source) VALUES (?, ?, 'public')",
            (client_id, temp_num),
        )
        order_id = cur_o.lastrowid
        order_number = f"ORD-{order_id:04d}"
        db.execute("UPDATE orders SET order_number = ? WHERE id = ?", (order_number, order_id))

        added = 0
        for idx, entry in enumerate(cart):
            d = db.execute("SELECT id FROM designs WHERE id = ? AND deleted_at IS NULL", (entry["design_id"],)).fetchone()
            if not d:
                continue
            karat = (request.form.get(f"karat_{idx}") or entry.get("karat") or "22K").strip()
            if karat not in KARAT_OPTIONS:
                karat = "22K"
            db.execute(
                "INSERT INTO order_items (order_id, design_id, remark, karat) VALUES (?, ?, ?, ?)",
                (order_id, d["id"], f"Karat: {karat}", karat),
            )
            added += 1

        db.commit()
        session["cart"] = []
        _audit("public_order_created", f"{order_number} ({name})", actor_role="client", actor_name=name)
        _notify_admin_new_order(order_number, name, phone, added)
        return render_template("order_confirmed.html", order_number=order_number, client_name=name)

    # ------------------------------------------------------------------
    # Uploader Portal (Staff — Upload ONLY, zero read access)
    # ------------------------------------------------------------------
    @app.route("/upload", methods=["GET", "POST"])
    @role_required("uploader", "admin")
    def uploader_upload():
        if request.method == "POST":
            if _check_rate_limit("upload", limit=30, window=300) >= 30:
                flash("Upload rate limit reached. Please wait a few minutes.", "error")
                return render_template("uploader_upload.html"), 429
            _record_rate_hit("upload")

            name = (request.form.get("name") or "").strip()
            subcategory_raw = (request.form.get("subcategory") or "").strip()
            weight_raw = (request.form.get("weight_grams") or "").strip()
            width_raw = (request.form.get("width_mm") or "").strip()
            img_file = request.files.get("image")
            stl_file = request.files.get("stl")
            subcategory = _default_subcategory(name, subcategory_raw)

            created: list[Path] = []
            try:
                if not name:
                    raise ValueError("Design name is required.")
                weight = _parse_optional_float(weight_raw, "Weight (g)")
                if weight is None or weight <= 0:
                    raise ValueError("Weight (g) must be greater than 0.")
                width = _parse_optional_float(width_raw, "Width (mm)")
                if width is None or width <= 0:
                    raise ValueError("Width (mm) must be greater than 0.")
                if not img_file or not img_file.filename:
                    raise ValueError("Design image is required.")
                img_ext = Path(img_file.filename).suffix.lower()
                if img_ext not in ALLOWED_IMAGE_EXTENSIONS:
                    raise ValueError("Invalid image format. Allowed: PNG, JPG, JPEG, WEBP.")

                img_bytes = img_file.read()
                stl_entries = []
                if stl_file and stl_file.filename:
                    stl_entries.append((stl_file.filename, stl_file.read()))

                bundle = _save_design_bundle(img_bytes, img_ext, stl_entries)
                created = bundle["created_files"]

                db = get_db()
                cur = db.execute(
                    """
                    INSERT INTO designs (
                        name, subcategory, weight_grams, width_mm, image_filename, stl_filename,
                        original_stl_name, code, phash, dhash, color_vec,
                        webp_filename, thumb_webp_filename, original_image_filename, uploaded_by
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, subcategory, weight, width, bundle["image_filename"], bundle["stl_filename"],
                        bundle["original_stl_name"], f"TMP-{uuid.uuid4().hex[:8]}",
                        bundle["phash"], bundle["dhash"], bundle["color_vec"],
                        bundle["webp_filename"], bundle["thumb_webp_filename"],
                        bundle["original_image_filename"], session.get("actor_name", "uploader"),
                    ),
                )
                did = cur.lastrowid
                code = f"JND-{did:04d}"
                db.execute("UPDATE designs SET code = ? WHERE id = ?", (code, did))
                db.commit()
                _vision_store_design_embeddings(did, img_bytes)
                _audit("design_uploaded", f"{code} ({name})")
                return render_template("uploader_upload.html", uploaded_ok=True)
            except ValueError as exc:
                for f in created:
                    _remove_file_quietly(f)
                flash(str(exc), "error")
                return render_template("uploader_upload.html"), 400
            except Exception:
                for f in created:
                    _remove_file_quietly(f)
                flash("Failed to upload design.", "error")
                return render_template("uploader_upload.html"), 500

        return render_template("uploader_upload.html", uploaded_ok=False)

    # ------------------------------------------------------------------
    # Admin Protected Media (Original High-Res Images)
    # ------------------------------------------------------------------
    @app.route("/images/<path:filename>")
    @login_required
    def serve_image(filename: str):
        safe = secure_filename(filename)
        if not safe or safe != filename:
            abort(404)
        data = _read_media_bytes("images", safe)
        if data is None:
            abort(404)
        mime = "image/webp" if safe.endswith(".webp") else ("image/png" if safe.endswith(".png") else "image/jpeg")
        resp = send_file(io.BytesIO(data), mimetype=mime, max_age=86400)
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    # ------------------------------------------------------------------
    # Admin Dashboard, Backups, Trash, Uploaders, Security, Audit Logs, Tags
    # ------------------------------------------------------------------
    @app.route("/admin")
    @login_required
    def admin_dashboard():
        db = get_db()
        last_bkp = db.execute("SELECT * FROM backup_runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1").fetchone()
        design_count = db.execute("SELECT COUNT(*) AS c FROM designs WHERE deleted_at IS NULL").fetchone()["c"]
        order_count = db.execute("SELECT COUNT(*) AS c FROM orders WHERE deleted_at IS NULL").fetchone()["c"]
        trash_count = db.execute("SELECT COUNT(*) AS c FROM designs WHERE deleted_at IS NOT NULL").fetchone()["c"]
        return render_template(
            "admin_dashboard.html",
            last_backup=last_bkp,
            design_count=design_count,
            order_count=order_count,
            trash_count=trash_count,
        )

    @app.route("/admin/backups")
    @login_required
    def admin_backups():
        runs = get_db().execute("SELECT * FROM backup_runs ORDER BY id DESC LIMIT 50").fetchall()
        return render_template("admin_backups.html", runs=runs)

    @app.route("/admin/backup/download")
    @login_required
    def admin_backup_download():
        db = get_db()
        db_path = Path(app.config["DB_PATH"]) if not app.config["DATABASE_URL"] else None
        zip_bytes, sha, count = build_full_backup_zip(db, _read_media_bytes, db_path)
        db.execute(
            "INSERT INTO backup_runs (destination, status, checksum_sha256, file_count, details) VALUES (?, 'ok', ?, ?, 'Manual download')",
            ("admin_download", sha, count),
        )
        db.commit()
        _audit("backup_downloaded", f"{count} files, sha256={sha[:12]}")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        return send_file(io.BytesIO(zip_bytes), mimetype="application/zip", as_attachment=True, download_name=f"jnd_full_backup_{ts}.zip")

    @app.route("/admin/backup/run", methods=["POST"])
    @login_required
    def admin_backup_run():
        db = get_db()
        db_path = Path(app.config["DB_PATH"]) if not app.config["DATABASE_URL"] else None
        results = run_versioned_backups(db, Path(app.config["BACKUPS_DIR"]), _read_media_bytes, db_path)
        for r in results:
            db.execute(
                "INSERT INTO backup_runs (destination, status, checksum_sha256, file_count, details) VALUES (?, ?, ?, ?, ?)",
                (r["destination"], r["status"], r.get("checksum", ""), r.get("file_count", 0), r.get("details", "")),
            )
        db.commit()
        _audit("backup_run", f"{len(results)} destination(s)")
        flash(f"Backup completed across {len(results)} destination(s).", "success")
        return redirect(url_for("admin_backups"))

    @app.route("/admin/trash")
    @login_required
    def admin_trash():
        db = get_db()
        designs = db.execute("SELECT * FROM designs WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC").fetchall()
        clients = db.execute("SELECT * FROM clients WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC").fetchall()
        orders = db.execute("SELECT * FROM orders WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC").fetchall()
        return render_template("admin_trash.html", designs=designs, clients=clients, orders=orders)

    @app.route("/admin/trash/restore/<kind>/<int:item_id>", methods=["POST"])
    @login_required
    def admin_trash_restore(kind: str, item_id: int):
        if kind not in {"designs", "clients", "orders"}:
            abort(404)
        db = get_db()
        db.execute(f"UPDATE {kind} SET deleted_at = NULL WHERE id = ?", (item_id,))
        db.commit()
        _audit("trash_restore", f"{kind} #{item_id}")
        flash("Item restored from Trash.", "success")
        return redirect(url_for("admin_trash"))

    @app.route("/admin/trash/purge/<kind>/<int:item_id>", methods=["POST"])
    @login_required
    def admin_trash_purge(kind: str, item_id: int):
        if kind not in {"designs", "clients", "orders"}:
            abort(404)
        db = get_db()
        if kind == "designs":
            d = db.execute("SELECT * FROM designs WHERE id = ? AND deleted_at IS NOT NULL", (item_id,)).fetchone()
            if not d:
                abort(404)
            db.execute("DELETE FROM designs WHERE id = ?", (item_id,))
            db.commit()
            for col in ("image_filename", "original_image_filename", "webp_filename", "thumb_webp_filename"):
                if d[col]:
                    _delete_media("images", d[col])
            if d["stl_filename"]:
                _delete_media("stl", d["stl_filename"])
        else:
            db.execute(f"DELETE FROM {kind} WHERE id = ? AND deleted_at IS NOT NULL", (item_id,))
            db.commit()
        _audit("trash_purge", f"{kind} #{item_id}")
        flash("Item permanently deleted.", "success")
        return redirect(url_for("admin_trash"))

    @app.route("/admin/uploaders")
    @login_required
    def admin_uploaders():
        uploaders = get_db().execute("SELECT id, username, is_active, created_at FROM uploaders ORDER BY id DESC").fetchall()
        return render_template("admin_uploaders.html", uploaders=uploaders)

    @app.route("/admin/uploaders/new", methods=["POST"])
    @login_required
    def admin_uploader_new():
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if not username or len(password) < 6:
            flash("Username and password (min 6 chars) are required.", "error")
            return redirect(url_for("admin_uploaders")), 400
        db = get_db()
        existing = db.execute("SELECT id FROM uploaders WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
        if existing:
            flash("Username already exists.", "error")
            return redirect(url_for("admin_uploaders")), 400
        db.execute(
            "INSERT INTO uploaders (username, password_hash, is_active) VALUES (?, ?, 1)",
            (username, generate_password_hash(password)),
        )
        db.commit()
        _audit("uploader_created", username)
        flash(f"Uploader '{username}' created.", "success")
        return redirect(url_for("admin_uploaders"))

    @app.route("/admin/uploaders/<int:uid>/toggle", methods=["POST"])
    @login_required
    def admin_uploader_toggle(uid: int):
        db = get_db()
        u = db.execute("SELECT id, username, is_active FROM uploaders WHERE id = ?", (uid,)).fetchone()
        if not u:
            abort(404)
        new_state = 0 if u["is_active"] else 1
        db.execute("UPDATE uploaders SET is_active = ? WHERE id = ?", (new_state, uid))
        db.commit()
        _audit("uploader_toggled", f"{u['username']} active={new_state}")
        flash(f"Uploader '{u['username']}' {'enabled' if new_state else 'disabled'}.", "success")
        return redirect(url_for("admin_uploaders"))

    @app.route("/admin/uploaders/<int:uid>/delete", methods=["POST"])
    @login_required
    def admin_uploader_delete(uid: int):
        db = get_db()
        u = db.execute("SELECT username FROM uploaders WHERE id = ?", (uid,)).fetchone()
        if not u:
            abort(404)
        db.execute("DELETE FROM uploaders WHERE id = ?", (uid,))
        db.commit()
        _audit("uploader_deleted", u["username"])
        flash(f"Uploader '{u['username']}' deleted.", "success")
        return redirect(url_for("admin_uploaders"))

    @app.route("/admin/logs")
    @login_required
    def admin_logs():
        logs = get_db().execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200").fetchall()
        return render_template("admin_logs.html", logs=logs)

    @app.route("/admin/security", methods=["GET", "POST"])
    @login_required
    def admin_security():
        db = get_db()
        current_secret = _get_totp_secret()
        pending_secret = session.get("pending_totp_secret") or ""

        if request.method == "POST":
            action = request.form.get("action")
            if action == "start_2fa":
                pending_secret = pyotp.random_base32()
                session["pending_totp_secret"] = pending_secret
            elif action == "verify_2fa":
                code = (request.form.get("otp_code") or "").strip()
                if pending_secret and pyotp.TOTP(pending_secret).verify(code, valid_window=1):
                    db.execute("DELETE FROM app_settings WHERE key = 'totp_secret'")
                    db.execute("INSERT INTO app_settings (key, value) VALUES ('totp_secret', ?)", (pending_secret,))
                    db.commit()
                    session.pop("pending_totp_secret", None)
                    _audit("2fa_enabled", "TOTP authenticator enabled")
                    flash("2-factor authentication enabled.", "success")
                    return redirect(url_for("admin_security"))
                flash("Invalid 6-digit code. Try again.", "error")
            elif action == "disable_2fa":
                db.execute("DELETE FROM app_settings WHERE key = 'totp_secret'")
                db.commit()
                _audit("2fa_disabled", "TOTP authenticator disabled")
                flash("2-factor authentication disabled.", "success")
                return redirect(url_for("admin_security"))

        qr_b64 = ""
        if pending_secret:
            uri = pyotp.TOTP(pending_secret).provisioning_uri(name="admin", issuer_name=app.config["BUSINESS_NAME"])
            import base64
            qr_b64 = base64.b64encode(generate_qr_png(uri)).decode("ascii")

        return render_template(
            "admin_security.html",
            totp_enabled=bool(current_secret),
            pending_secret=pending_secret,
            qr_b64=qr_b64,
        )

    @app.route("/admin/tags")
    @login_required
    def admin_tags():
        designs = get_db().execute("SELECT * FROM designs WHERE deleted_at IS NULL ORDER BY id DESC").fetchall()
        return render_template("admin_tags.html", designs=designs)

    @app.route("/admin/tags/<int:design_id>/edit", methods=["POST"])
    @login_required
    def admin_tag_edit(design_id: int):
        tag_notes = (request.form.get("tag_notes") or "").strip()[:80]
        code = (request.form.get("code") or "").strip().upper()[:32]
        db = get_db()
        if code:
            db.execute("UPDATE designs SET code = ?, tag_notes = ? WHERE id = ?", (code, tag_notes, design_id))
        else:
            db.execute("UPDATE designs SET tag_notes = ? WHERE id = ?", (tag_notes, design_id))
        db.commit()
        _audit("tag_updated", f"design #{design_id}")
        flash("Tag details updated.", "success")
        return redirect(url_for("admin_tags"))

    @app.route("/admin/tags/pdf")
    @login_required
    def admin_tags_pdf():
        ids = request.args.getlist("ids", type=int)
        db = get_db()
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = db.execute(f"SELECT * FROM designs WHERE id IN ({placeholders}) AND deleted_at IS NULL", ids).fetchall()
        else:
            rows = db.execute("SELECT * FROM designs WHERE deleted_at IS NULL ORDER BY id DESC").fetchall()
        if not rows:
            flash("No designs selected for tag printing.", "error")
            return redirect(url_for("admin_tags"))
        pdf_bytes = generate_tags_pdf([dict(r) for r in rows], request.url_root, app.config["BUSINESS_NAME"])
        return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf", as_attachment=True, download_name="jnd_tags.pdf")

    # ------------------------------------------------------------------
    # Admin Designs CRUD & Bulk Import
    # ------------------------------------------------------------------
    @app.route("/designs")
    @login_required
    def designs_list():
        all_designs, filters, filter_error = _query_filtered_designs(request.args)
        if filter_error:
            flash(filter_error, "error")
        designs, pagination = _paginate_designs(all_designs, request.args, per_page=24)
        return render_template("designs.html", designs=designs, filters=filters, pagination=pagination)

    def _extract_rar_to_dir(rar_path: Path, extract_dir: Path) -> None:
        unrar_candidates = [
            shutil.which("unrar"),
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ]
        unrar_bin = next((p for p in unrar_candidates if p and Path(p).exists()), None)
        sevenz_candidates = [shutil.which("7z"), r"C:\Program Files\7-Zip\7z.exe"]
        sevenz_bin = next((p for p in sevenz_candidates if p and Path(p).exists()), None)

        if unrar_bin:
            cmd = [unrar_bin, "x", "-o+", "-inul", str(rar_path), str(extract_dir) + os.sep]
        elif sevenz_bin:
            cmd = [sevenz_bin, "x", "-y", f"-o{extract_dir}", str(rar_path)]
        elif shutil.which("tar"):
            cmd = ["tar", "-xf", str(rar_path), "-C", str(extract_dir)]
        else:
            raise ValueError("RAR extraction tool (UnRAR / 7-Zip) is not installed on this machine.")

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            raise ValueError("Invalid or corrupted .rar file.")

    def _infer_subcategory_from_folder_key(folder_key: str, name: str, explicit: str = "") -> str:
        if explicit and explicit.strip():
            return explicit.strip()
        parts = [p.strip() for p in (folder_key or "").split("/") if p.strip()]
        generic_skip = {"files", "inbox", "designs", "design", "new folder", "all", "upload", "uploads"}
        tags: list[str] = []
        for seg in parts[:-1]:
            low = seg.lower()
            if low in generic_skip or re.match(r"^\d", low) or re.search(r"\b(mm|gm|grm|in|inch)\b", low):
                continue
            if len(seg) >= 2 and seg not in tags:
                tags.append(seg)
        if tags:
            return ", ".join(tags)
        return _default_subcategory(name)

    def _import_folder_items(
        folders: dict[str, list[tuple[str, int, callable]]],
        folder_docs: dict[str, list[str]],
        subcategory_override: str = "",
    ) -> tuple[list[dict], list[dict]]:
        imported: list[dict] = []
        skipped: list[dict] = []
        db = get_db()

        for folder_key, entries in sorted(folders.items()):
            has_media = any(
                Path(fn).suffix.lower() in (ALLOWED_IMAGE_EXTENSIONS | ALLOWED_STL_EXTENSIONS)
                for fn, _, _ in entries
            )
            if not has_media:
                continue

            parts = folder_key.split("/")
            folder_name = parts[-1]
            extra_texts: list[str] = list(folder_docs.get(folder_key, []))
            extra_texts.extend(fn for fn, _, _ in entries)
            for depth in range(len(parts) - 1, 0, -1):
                anc_key = "/".join(parts[:depth])
                extra_texts.append(parts[depth - 1])
                extra_texts.extend(folder_docs.get(anc_key, []))

            created_files: list[Path] = []
            try:
                name, weight, width = parse_design_folder_name(folder_name, extra_texts)
                img_entry = None
                stl_entries_raw = []
                for filename, size, reader in sorted(entries, key=lambda x: x[0].lower()):
                    ext = Path(filename).suffix.lower()
                    if ext in ALLOWED_IMAGE_EXTENSIONS and img_entry is None:
                        img_entry = (filename, size, reader)
                    elif ext in ALLOWED_STL_EXTENSIONS:
                        stl_entries_raw.append((filename, size, reader))

                if not img_entry:
                    raise ValueError("No design image (PNG/JPG/WEBP) found in folder.")
                if not stl_entries_raw:
                    raise ValueError("No .stl file found in folder.")
                if img_entry[1] > MAX_UPLOAD_BYTES or any(s[1] > MAX_UPLOAD_BYTES for s in stl_entries_raw):
                    raise ValueError("File inside folder exceeds 2 GB limit.")

                img_bytes = img_entry[2]()
                stl_pairs = [(Path(s[0]).name, s[2]()) for s in stl_entries_raw]
                bundle = _save_design_bundle(img_bytes, Path(img_entry[0]).suffix, stl_pairs)
                created_files = bundle["created_files"]

                cur = db.execute(
                    """
                    INSERT INTO designs (
                        name, subcategory, weight_grams, width_mm, image_filename, stl_filename,
                        original_stl_name, code, phash, dhash, color_vec,
                        webp_filename, thumb_webp_filename, original_image_filename, uploaded_by
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, _infer_subcategory_from_folder_key(folder_key, name, subcategory_override), weight, width, bundle["image_filename"], bundle["stl_filename"],
                        bundle["original_stl_name"], f"TMP-{uuid.uuid4().hex[:8]}",
                        bundle["phash"], bundle["dhash"], bundle["color_vec"],
                        bundle["webp_filename"], bundle["thumb_webp_filename"],
                        bundle["original_image_filename"], session.get("actor_name", "admin"),
                    ),
                )
                did = cur.lastrowid
                code = f"JND-{did:04d}"
                db.execute("UPDATE designs SET code = ? WHERE id = ?", (code, did))
                db.commit()
                _vision_store_design_embeddings(did, img_bytes)
                imported.append({"name": name, "weight": weight, "width": width, "code": code})
            except Exception as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                skipped.append({"folder": folder_name, "reason": str(exc)})

        return imported, skipped

    @app.route("/designs/sync-gdrive", methods=["POST"])
    @login_required
    def design_sync_gdrive():
        if gdrive is None:
            flash("Google Drive is not configured.", "error")
            return redirect(url_for("design_bulk_upload"))
        subcategory_raw = (request.form.get("subcategory") or "").strip()
        force_refresh = request.form.get("auto_batch") != "1"
        raw_folders, folder_docs = gdrive.walk_inbox(force=force_refresh)
        if not raw_folders:
            existing_count = get_db().execute(
                "SELECT COUNT(*) AS c FROM designs WHERE deleted_at IS NULL"
            ).fetchone()["c"]
            flash(
                f"Google Drive is already synced ({existing_count} design(s) in catalog). "
                "To import new designs, place design folders inside 'JND Studio Cloud/Inbox' "
                "or directly inside 'JND Studio Cloud' and click Sync again.",
                "success",
            )
            return redirect(url_for("design_bulk_upload"))

        db = get_db()
        existing_rows = db.execute(
            "SELECT name, weight_grams, width_mm FROM designs WHERE deleted_at IS NULL"
        ).fetchall()
        existing_keys = {
            (r["name"].strip().lower(), round(float(r["weight_grams"]), 3), round(float(r["width_mm"]), 2))
            for r in existing_rows
        }

        processed_fkeys: set[str] = app.config.setdefault("_GDRIVE_PROCESSED_FKEYS", set())
        if request.form.get("reset") == "1":
            processed_fkeys.clear()

        pending_folders: dict[str, list[tuple[str, int, callable]]] = {}
        for fkey, entries in sorted(raw_folders.items()):
            if fkey in processed_fkeys:
                continue
            has_media = any(
                Path(e["name"]).suffix.lower() in (ALLOWED_IMAGE_EXTENSIONS | ALLOWED_STL_EXTENSIONS)
                for e in entries
            )
            if not has_media:
                continue
            parts = fkey.split("/")
            folder_name = parts[-1]
            extra_texts: list[str] = list(folder_docs.get(fkey, []))
            extra_texts.extend(e["name"] for e in entries)
            for depth in range(len(parts) - 1, 0, -1):
                anc_key = "/".join(parts[:depth])
                extra_texts.append(parts[depth - 1])
                extra_texts.extend(folder_docs.get(anc_key, []))
            try:
                pname, pweight, pwidth = parse_design_folder_name(folder_name, extra_texts)
                if (pname.strip().lower(), round(float(pweight), 3), round(float(pwidth), 2)) in existing_keys:
                    processed_fkeys.add(fkey)
                    continue
            except Exception:
                pass
            pending_folders[fkey] = [
                (e["name"], e["size"], lambda fid=e["id"]: gdrive.download_by_id(fid)) for e in entries
            ]

        if not pending_folders:
            processed_fkeys.clear()
            flash(
                f"All folders in Google Drive are synced ({len(existing_rows)} design(s) in catalog).",
                "success",
            )
            return redirect(url_for("design_bulk_upload"))

        batch_limit = 1
        batch_items = list(pending_folders.items())[:batch_limit]
        remaining = max(0, len(pending_folders) - len(batch_items))

        # Stream-safe path: 1 STL -> server-side Drive copy (0 MB RAM);
        # multi-STL -> stream each STL to /tmp disk, zip on disk, upload in 4 MB chunks (~10 MB RAM).
        imported: list[dict] = []
        skipped: list[dict] = []
        for fkey, _entries_callables in batch_items:
            processed_fkeys.add(fkey)
            raw_entries = list(raw_folders[fkey])
            parts = fkey.split("/")
            folder_name = parts[-1]
            extra_texts: list[str] = list(folder_docs.get(fkey, []))
            extra_texts.extend(e["name"] for e in raw_entries)
            for depth in range(len(parts) - 1, 0, -1):
                anc_key = "/".join(parts[:depth])
                extra_texts.append(parts[depth - 1])
                extra_texts.extend(folder_docs.get(anc_key, []))

            img_entry = None
            stl_entries_meta = []
            for e in sorted(raw_entries, key=lambda x: x["name"].lower()):
                ext = Path(e["name"]).suffix.lower()
                if ext in ALLOWED_IMAGE_EXTENSIONS and img_entry is None:
                    img_entry = e
                elif ext in ALLOWED_STL_EXTENSIONS:
                    stl_entries_meta.append(e)

            created_files: list[Path] = []
            try:
                name, weight, width = parse_design_folder_name(folder_name, extra_texts)
                if not img_entry:
                    raise ValueError("No design image (PNG/JPG/WEBP) found in folder.")
                if not stl_entries_meta:
                    raise ValueError("No .stl file found in folder.")
                if img_entry["size"] > MAX_UPLOAD_BYTES or any(s["size"] > MAX_UPLOAD_BYTES for s in stl_entries_meta):
                    raise ValueError("File inside folder exceeds 2 GB limit.")

                img_bytes = gdrive.download_by_id(img_entry["id"])
                bundle = _save_design_bundle(img_bytes, Path(img_entry["name"]).suffix, [])
                created_files = bundle["created_files"]

                if len(stl_entries_meta) == 1:
                    stl_uuid = f"{uuid.uuid4().hex}.stl"
                    gdrive.copy_to_folder(stl_entries_meta[0]["id"], "stl", stl_uuid)
                    orig_stl_name = secure_filename(Path(stl_entries_meta[0]["name"]).name) or "model.stl"
                else:
                    uid_base = uuid.uuid4().hex
                    multi_parts: list[dict[str, str]] = []
                    used_arc: set[str] = set()
                    for idx_s, s_meta in enumerate(stl_entries_meta):
                        part_uuid = f"{uid_base}_{idx_s + 1}.stl"
                        gdrive.copy_to_folder(s_meta["id"], "stl", part_uuid)
                        cand = secure_filename(Path(s_meta["name"]).name) or f"part_{idx_s + 1}.stl"
                        cnt = 2
                        while cand.lower() in used_arc:
                            cand = f"{Path(cand).stem}_{cnt}.stl"
                            cnt += 1
                        used_arc.add(cand.lower())
                        multi_parts.append({"f": part_uuid, "n": cand})
                    stl_uuid = "multi:" + json.dumps(multi_parts)
                    orig_stl_name = secure_filename(f"{name}_STL.zip") or "models.zip"

                cur = db.execute(
                    """
                    INSERT INTO designs (
                        name, subcategory, weight_grams, width_mm, image_filename, stl_filename,
                        original_stl_name, code, phash, dhash, color_vec,
                        webp_filename, thumb_webp_filename, original_image_filename, uploaded_by
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, _infer_subcategory_from_folder_key(fkey, name, subcategory_raw), weight, width, bundle["image_filename"], stl_uuid,
                        orig_stl_name, f"TMP-{uuid.uuid4().hex[:8]}",
                        bundle["phash"], bundle["dhash"], bundle["color_vec"],
                        bundle["webp_filename"], bundle["thumb_webp_filename"],
                        bundle["original_image_filename"], session.get("actor_name", "admin"),
                    ),
                )
                did = cur.lastrowid
                code = f"JND-{did:04d}"
                db.execute("UPDATE designs SET code = ? WHERE id = ?", (code, did))
                db.commit()
                _vision_store_design_embeddings(did, img_bytes)
                imported.append({"name": name, "weight": weight, "width": width, "code": code})
            except Exception as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                skipped.append({"folder": folder_name, "reason": str(exc)})

        gc.collect()
        if imported:
            msg = f"Synced {len(imported)} design(s) from Google Drive."
            if remaining:
                msg += f" {remaining} folder(s) remaining — continuing…"
            flash(msg, "success")
        if skipped:
            flash(f"Skipped {len(skipped)} folder(s) from Google Drive. See details below.", "error")
        return render_template(
            "bulk_upload.html",
            results={"imported": imported, "skipped": skipped, "remaining": remaining, "subcategory": subcategory_raw},
        )

    @app.route("/designs/drive-uploader")
    @role_required("admin", "uploader")
    def design_drive_uploader():
        return render_template("drive_uploader.html")

    @app.route("/api/gdrive-upload-session", methods=["POST"])
    @role_required("admin", "uploader")
    def api_gdrive_upload_session():
        if gdrive is None:
            return jsonify({"error": "Google Drive is not configured."}), 400
        payload = request.get_json(silent=True) or {}
        raw_parts = payload.get("path_parts") or []
        filename = (payload.get("filename") or "").strip()
        mime_type = (payload.get("mime_type") or "application/octet-stream").strip()
        size = int(payload.get("size") or 0)
        if not filename:
            return jsonify({"error": "Missing filename."}), 400
        clean_parts = [str(p).strip() for p in raw_parts if str(p).strip() and str(p).strip() not in {".", ".."}]
        origin = request.headers.get("Origin") or request.host_url.rstrip("/")
        try:
            upload_url = gdrive.create_resumable_upload_url(clean_parts, filename, mime_type, size, origin=origin)
            return jsonify({"upload_url": upload_url})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    @app.route("/designs/bulk", methods=["GET", "POST"])
    @login_required
    def design_bulk_upload():
        results = None
        if request.method == "POST":
            subcategory_raw = (request.form.get("subcategory") or "").strip()
            archive_storage = request.files.get("zip_file")
            if not archive_storage or not archive_storage.filename:
                flash("Please choose a .zip or .rar file to upload.", "error")
                return render_template("bulk_upload.html", results=None), 400
            archive_ext = Path(archive_storage.filename).suffix.lower()
            if archive_ext not in {".zip", ".rar"}:
                flash("Only .zip and .rar files are supported for bulk upload.", "error")
                return render_template("bulk_upload.html", results=None), 400

            folders: dict[str, list[tuple[str, int, callable]]] = {}
            folder_docs: dict[str, list[str]] = {}
            ignore_names = {"thumbs.db", "desktop.ini", ".ds_store"}

            with tempfile.TemporaryDirectory() as tmp_dir:
                archive_path = Path(tmp_dir) / f"upload{archive_ext}"
                archive_storage.save(archive_path)
                if archive_path.stat().st_size == 0:
                    flash("Uploaded archive file is empty.", "error")
                    return render_template("bulk_upload.html", results=None), 400

                if archive_ext == ".zip":
                    try:
                        zf = zipfile.ZipFile(archive_path, "r")
                    except zipfile.BadZipFile:
                        flash("Invalid or corrupted .zip file.", "error")
                        return render_template("bulk_upload.html", results=None), 400
                    with zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            parts = [p for p in Path(info.filename).parts if p not in ("", ".")]
                            if not parts or any(p == "__MACOSX" or p.startswith("._") or p.startswith(".") for p in parts):
                                continue
                            if parts[-1].lower() in ignore_names or len(parts) < 2:
                                continue
                            folder_key = "/".join(parts[:-1])
                            if Path(parts[-1]).suffix.lower() in {".pdf", ".txt"}:
                                folder_docs.setdefault(folder_key, []).append(parts[-1])
                            else:
                                folders.setdefault(folder_key, []).append(
                                    (info.filename, info.file_size, lambda i=info: zf.read(i))
                                )
                        if not folders:
                            flash("No design folders found inside the .zip file.", "error")
                            return render_template("bulk_upload.html", results=None), 400
                        imported, skipped = _import_folder_items(folders, folder_docs, subcategory_raw)
                else:
                    extract_dir = Path(tmp_dir) / "extracted"
                    extract_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        _extract_rar_to_dir(archive_path, extract_dir)
                    except ValueError as exc:
                        flash(str(exc), "error")
                        return render_template("bulk_upload.html", results=None), 400
                    extract_root = extract_dir.resolve()
                    for file_path in extract_dir.rglob("*"):
                        if not file_path.is_file():
                            continue
                        resolved = file_path.resolve()
                        if not resolved.is_relative_to(extract_root):
                            continue
                        rel_parts = resolved.relative_to(extract_root).parts
                        if not rel_parts or any(
                            p == "__MACOSX" or p.startswith("._") or p.startswith(".") for p in rel_parts
                        ):
                            continue
                        if rel_parts[-1].lower() in ignore_names or len(rel_parts) < 2:
                            continue
                        folder_key = "/".join(rel_parts[:-1])
                        if resolved.suffix.lower() in {".pdf", ".txt"}:
                            folder_docs.setdefault(folder_key, []).append(resolved.name)
                        else:
                            size = resolved.stat().st_size
                            folders.setdefault(folder_key, []).append(
                                (resolved.name, size, lambda p=resolved: p.read_bytes())
                            )
                    if not folders:
                        flash("No design folders found inside the .rar file.", "error")
                        return render_template("bulk_upload.html", results=None), 400
                    imported, skipped = _import_folder_items(folders, folder_docs, subcategory_raw)

            results = {"imported": imported, "skipped": skipped}
            _audit("bulk_upload", f"imported={len(imported)}, skipped={len(skipped)}")
            if imported:
                flash(f"Successfully imported {len(imported)} design(s).", "success")
            if skipped:
                flash(f"Skipped {len(skipped)} folder(s). See details below.", "error")

        return render_template("bulk_upload.html", results=results)

    @app.route("/designs/new", methods=["GET", "POST"])
    @login_required
    def design_new():
        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            subcategory_raw = (request.form.get("subcategory") or "").strip()
            weight_raw = (request.form.get("weight_grams") or "").strip()
            width_raw = (request.form.get("width_mm") or "").strip()
            action = request.form.get("action") or "save"
            subcategory = _default_subcategory(name, subcategory_raw)

            created_files: list[Path] = []
            try:
                if not name:
                    raise ValueError("Design name is required.")
                weight = _parse_optional_float(weight_raw, "Weight (g)")
                if weight is None or weight <= 0:
                    raise ValueError("Weight (g) must be greater than 0.")
                width = _parse_optional_float(width_raw, "Width (mm)")
                if width is None or width <= 0:
                    raise ValueError("Width (mm) must be greater than 0.")

                img_file = request.files.get("image")
                if not img_file or not img_file.filename:
                    raise ValueError("Design image is required.")
                img_ext = Path(img_file.filename).suffix.lower()
                if img_ext not in ALLOWED_IMAGE_EXTENSIONS:
                    raise ValueError("Invalid image format. Allowed: PNG, JPG, JPEG, WEBP.")
                img_bytes = img_file.read()

                stl_file = request.files.get("stl")
                if not stl_file or not stl_file.filename:
                    raise ValueError("STL file is required.")
                stl_bytes = stl_file.read()

                bundle = _save_design_bundle(img_bytes, img_ext, [(stl_file.filename, stl_bytes)])
                created_files = bundle["created_files"]

                dup = _find_duplicate_design(bundle["phash"], bundle["dhash"], bundle["color_vec"])

                db = get_db()
                cur = db.execute(
                    """
                    INSERT INTO designs (
                        name, subcategory, weight_grams, width_mm, image_filename, stl_filename,
                        original_stl_name, code, phash, dhash, color_vec,
                        webp_filename, thumb_webp_filename, original_image_filename, uploaded_by
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name, subcategory, weight, width, bundle["image_filename"], bundle["stl_filename"],
                        bundle["original_stl_name"], f"TMP-{uuid.uuid4().hex[:8]}",
                        bundle["phash"], bundle["dhash"], bundle["color_vec"],
                        bundle["webp_filename"], bundle["thumb_webp_filename"],
                        bundle["original_image_filename"], "admin",
                    ),
                )
                did = cur.lastrowid
                code = f"JND-{did:04d}"
                db.execute("UPDATE designs SET code = ? WHERE id = ?", (code, did))
                db.commit()
                _vision_store_design_embeddings(did, img_bytes)
                _audit("design_added", f"{code} ({name})")
                if dup:
                    flash(f"Warning: looks similar/duplicate to existing {dup['code']} ({dup['name']}).", "error")
            except ValueError as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                flash(str(exc), "error")
                return render_template("design_form.html", design=None, form_data={"name": name, "subcategory": subcategory_raw, "weight_grams": weight_raw, "width_mm": width_raw}), 400
            except Exception:
                for f in created_files:
                    _remove_file_quietly(f)
                flash("Failed to save design.", "error")
                return render_template("design_form.html", design=None, form_data={"name": name, "subcategory": subcategory_raw, "weight_grams": weight_raw, "width_mm": width_raw}), 500

            flash(f"Design '{name}' added.", "success")
            if action == "save_and_add":
                return redirect(url_for("design_new"))
            return redirect(url_for("designs_list"))

        return render_template("design_form.html", design=None, form_data={})

    @app.route("/designs/<int:design_id>/edit", methods=["GET", "POST"])
    @login_required
    def design_edit(design_id: int):
        db = get_db()
        design = db.execute("SELECT * FROM designs WHERE id = ? AND deleted_at IS NULL", (design_id,)).fetchone()
        if not design:
            abort(404)

        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            subcategory_raw = (request.form.get("subcategory") or "").strip()
            weight_raw = (request.form.get("weight_grams") or "").strip()
            width_raw = (request.form.get("width_mm") or "").strip()
            subcategory = _default_subcategory(name, subcategory_raw)

            created_files: list[Path] = []
            files_to_delete_after_commit: list[tuple[str, str]] = []

            new_image_filename = design["image_filename"]
            new_orig_img = design["original_image_filename"]
            new_webp = design["webp_filename"]
            new_thumb = design["thumb_webp_filename"]
            new_phash = design["phash"]
            new_dhash = design["dhash"]
            new_vec = design["color_vec"]
            new_stl_filename = design["stl_filename"]
            new_original_stl_name = design["original_stl_name"]

            try:
                if not name:
                    raise ValueError("Design name is required.")
                weight = _parse_optional_float(weight_raw, "Weight (g)")
                if weight is None or weight <= 0:
                    raise ValueError("Weight (g) must be greater than 0.")
                width = _parse_optional_float(width_raw, "Width (mm)")
                if width is None or width <= 0:
                    raise ValueError("Width (mm) must be greater than 0.")

                img_file = request.files.get("image")
                if img_file and img_file.filename:
                    img_ext = Path(img_file.filename).suffix.lower()
                    if img_ext not in ALLOWED_IMAGE_EXTENSIONS:
                        raise ValueError("Invalid image format. Allowed: PNG, JPG, JPEG, WEBP.")
                    bundle = _save_design_bundle(img_file.read(), img_ext, [])
                    created_files.extend(bundle["created_files"])
                    for col in ("image_filename", "original_image_filename", "webp_filename", "thumb_webp_filename"):
                        if design[col]:
                            files_to_delete_after_commit.append(("images", design[col]))
                    new_image_filename = bundle["image_filename"]
                    new_orig_img = bundle["original_image_filename"]
                    new_webp = bundle["webp_filename"]
                    new_thumb = bundle["thumb_webp_filename"]
                    new_phash = bundle["phash"]
                    new_dhash = bundle["dhash"]
                    new_vec = bundle["color_vec"]

                stl_file = request.files.get("stl")
                if stl_file and stl_file.filename:
                    new_stl_filename = f"{uuid.uuid4().hex}.stl"
                    new_stl_path = Path(app.config["STL_DIR"]) / new_stl_filename
                    new_original_stl_name = validate_and_save_stl(stl_file, new_stl_path)
                    created_files.append(new_stl_path)
                    _sync_to_cloud("stl", new_stl_filename, new_stl_path)
                    if design["stl_filename"]:
                        files_to_delete_after_commit.append(("stl", design["stl_filename"]))

                db.execute(
                    """
                    UPDATE designs
                    SET name = ?, subcategory = ?, weight_grams = ?, width_mm = ?,
                        image_filename = ?, original_image_filename = ?,
                        webp_filename = ?, thumb_webp_filename = ?,
                        phash = ?, dhash = ?, color_vec = ?,
                        stl_filename = ?, original_stl_name = ?
                    WHERE id = ?
                    """,
                    (
                        name, subcategory, weight, width,
                        new_image_filename, new_orig_img, new_webp, new_thumb,
                        new_phash, new_dhash, new_vec,
                        new_stl_filename, new_original_stl_name, design_id,
                    ),
                )
                db.commit()
                _audit("design_edited", f"#{design_id} ({name})")
            except ValueError as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                flash(str(exc), "error")
                return render_template("design_form.html", design=design, form_data={"name": name, "subcategory": subcategory_raw, "weight_grams": weight_raw, "width_mm": width_raw}), 400
            except Exception:
                for f in created_files:
                    _remove_file_quietly(f)
                flash("Failed to update design.", "error")
                return render_template("design_form.html", design=design, form_data={"name": name, "subcategory": subcategory_raw, "weight_grams": weight_raw, "width_mm": width_raw}), 500

            for kind, old_name in files_to_delete_after_commit:
                _delete_media(kind, old_name)

            flash(f"Design '{name}' updated.", "success")
            return redirect(url_for("designs_list"))

        return render_template("design_form.html", design=design, form_data=dict(design))

    @app.route("/designs/<int:design_id>/delete", methods=["POST"])
    @login_required
    def design_delete(design_id: int):
        db = get_db()
        design = db.execute("SELECT * FROM designs WHERE id = ? AND deleted_at IS NULL", (design_id,)).fetchone()
        if not design:
            abort(404)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE designs SET deleted_at = ? WHERE id = ?", (now_str, design_id))
        db.commit()
        _audit("design_soft_deleted", f"#{design_id} ({design['name']})")
        flash(f"Design '{design['name']}' moved to Trash.", "success")
        return redirect(url_for("designs_list"))

    # ------------------------------------------------------------------
    # Admin Clients & Orders
    # ------------------------------------------------------------------
    @app.route("/clients")
    @login_required
    def clients_list():
        clients = get_db().execute(
            """
            SELECT c.*, COUNT(o.id) AS order_count
            FROM clients c
            LEFT JOIN orders o ON o.client_id = c.id AND o.deleted_at IS NULL
            WHERE c.deleted_at IS NULL
            GROUP BY c.id
            ORDER BY c.id DESC
            """
        ).fetchall()
        return render_template("clients.html", clients=clients)

    @app.route("/clients/new", methods=["GET", "POST"])
    @login_required
    def client_new():
        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            firm_name = (request.form.get("firm_name") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            notes = (request.form.get("notes") or "").strip()
            if not name:
                flash("Client name is required.", "error")
                return render_template("client_form.html", form_data={"name": name, "firm_name": firm_name, "phone": phone, "notes": notes}), 400
            db = get_db()
            cur = db.execute(
                "INSERT INTO clients (name, firm_name, phone, notes) VALUES (?, ?, ?, ?)",
                (name, firm_name, phone, notes),
            )
            db.commit()
            _audit("client_added", name)
            flash(f"Client '{name}' added.", "success")
            return redirect(url_for("client_detail", client_id=cur.lastrowid))

        return render_template("client_form.html", form_data={})

    @app.route("/clients/<int:client_id>")
    @login_required
    def client_detail(client_id: int):
        db = get_db()
        client = db.execute("SELECT * FROM clients WHERE id = ? AND deleted_at IS NULL", (client_id,)).fetchone()
        if not client:
            abort(404)
        orders = db.execute(
            """
            SELECT o.*, COUNT(oi.id) AS item_count
            FROM orders o
            LEFT JOIN order_items oi ON oi.order_id = o.id
            WHERE o.client_id = ? AND o.deleted_at IS NULL
            GROUP BY o.id
            ORDER BY o.id DESC
            """,
            (client_id,),
        ).fetchall()
        return render_template("client_detail.html", client=client, orders=orders)

    @app.route("/clients/<int:client_id>/delete", methods=["POST"])
    @login_required
    def client_delete(client_id: int):
        db = get_db()
        client = db.execute("SELECT * FROM clients WHERE id = ? AND deleted_at IS NULL", (client_id,)).fetchone()
        if not client:
            abort(404)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE clients SET deleted_at = ? WHERE id = ?", (now_str, client_id))
        db.commit()
        _audit("client_soft_deleted", client["name"])
        flash(f"Client '{client['name']}' moved to Trash.", "success")
        return redirect(url_for("clients_list"))

    @app.route("/clients/<int:client_id>/orders/new", methods=["POST"])
    @login_required
    def order_create(client_id: int):
        db = get_db()
        client = db.execute("SELECT * FROM clients WHERE id = ? AND deleted_at IS NULL", (client_id,)).fetchone()
        if not client:
            abort(404)
        temp_number = f"TMP-{uuid.uuid4().hex[:12]}"
        cur = db.execute("INSERT INTO orders (client_id, order_number) VALUES (?, ?)", (client_id, temp_number))
        order_id = cur.lastrowid
        order_number = f"ORD-{order_id:04d}"
        db.execute("UPDATE orders SET order_number = ? WHERE id = ?", (order_number, order_id))
        db.commit()
        _audit("order_created", order_number)
        flash(f"Order {order_number} created.", "success")
        return redirect(url_for("order_detail", order_id=order_id))

    def _filter_redirect_params(form) -> dict[str, str]:
        params = {}
        for key in ("q", "weight_min", "weight_max", "width_min", "width_max"):
            val = (form.get(key) or "").strip()
            if val:
                params[key] = val
        return params

    @app.route("/orders/<int:order_id>")
    @login_required
    def order_detail(order_id: int):
        db = get_db()
        order = db.execute(
            """
            SELECT o.*, c.name AS client_name, c.firm_name AS client_firm, c.phone AS client_phone
            FROM orders o
            JOIN clients c ON c.id = o.client_id
            WHERE o.id = ? AND o.deleted_at IS NULL
            """,
            (order_id,),
        ).fetchone()
        if not order:
            abort(404)

        selected_items = db.execute(
            """
            SELECT oi.id AS item_id, oi.remark, oi.karat, oi.design_id,
                   d.name, d.code, d.weight_grams, d.width_mm, d.image_filename, d.thumb_webp_filename, d.original_stl_name
            FROM order_items oi
            JOIN designs d ON d.id = oi.design_id
            WHERE oi.order_id = ?
            ORDER BY oi.id ASC
            """,
            (order_id,),
        ).fetchall()
        selected_design_ids = {row["design_id"] for row in selected_items}
        designs, filters, filter_error = _query_filtered_designs(request.args)
        if filter_error:
            flash(filter_error, "error")

        wa_text = quote(f"Hello {order['client_name']}, your order {order['order_number']} ({len(selected_items)} designs) from {app.config['BUSINESS_NAME']} is ready.")
        wa_phone = re.sub(r"\D+", "", order["client_phone"] or "")
        wa_link = f"https://wa.me/{wa_phone}?text={wa_text}" if wa_phone else f"https://wa.me/?text={wa_text}"

        return render_template(
            "order_detail.html",
            order=order,
            selected_items=selected_items,
            selected_design_ids=selected_design_ids,
            designs=designs,
            filters=filters,
            wa_link=wa_link,
        )

    @app.route("/orders/<int:order_id>/add", methods=["POST"])
    @login_required
    def order_add_item(order_id: int):
        db = get_db()
        if not db.execute("SELECT id FROM orders WHERE id = ? AND deleted_at IS NULL", (order_id,)).fetchone():
            abort(404)
        design_id = request.form.get("design_id", type=int)
        design = db.execute("SELECT id, name FROM designs WHERE id = ? AND deleted_at IS NULL", (design_id,)).fetchone()
        if not design:
            abort(404)
        remark = (request.form.get("remark") or "").strip()
        if len(remark) > MAX_REMARK_LENGTH:
            flash(f"Remark cannot exceed {MAX_REMARK_LENGTH} characters.", "error")
            return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))
        db.execute("INSERT INTO order_items (order_id, design_id, remark) VALUES (?, ?, ?)", (order_id, design_id, remark))
        db.commit()
        flash(f"Added '{design['name']}' to order.", "success")
        return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

    @app.route("/orders/<int:order_id>/items/<int:item_id>/update", methods=["POST"])
    @login_required
    def order_update_item(order_id: int, item_id: int):
        db = get_db()
        if not db.execute("SELECT id FROM order_items WHERE id = ? AND order_id = ?", (item_id, order_id)).fetchone():
            abort(404)
        remark = (request.form.get("remark") or "").strip()
        if len(remark) > MAX_REMARK_LENGTH:
            flash(f"Remark cannot exceed {MAX_REMARK_LENGTH} characters.", "error")
            return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))
        db.execute("UPDATE order_items SET remark = ? WHERE id = ?", (remark, item_id))
        db.commit()
        flash("Remark updated.", "success")
        return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

    @app.route("/orders/<int:order_id>/items/<int:item_id>/remove", methods=["POST"])
    @login_required
    def order_remove_item(order_id: int, item_id: int):
        db = get_db()
        if not db.execute("SELECT id FROM order_items WHERE id = ? AND order_id = ?", (item_id, order_id)).fetchone():
            abort(404)
        db.execute("DELETE FROM order_items WHERE id = ?", (item_id,))
        db.commit()
        flash("Design removed from order.", "success")
        return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

    @app.route("/orders/<int:order_id>/delete", methods=["POST"])
    @login_required
    def order_delete(order_id: int):
        db = get_db()
        order = db.execute("SELECT id, client_id, order_number FROM orders WHERE id = ? AND deleted_at IS NULL", (order_id,)).fetchone()
        if not order:
            abort(404)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE orders SET deleted_at = ? WHERE id = ?", (now_str, order_id))
        db.commit()
        _audit("order_soft_deleted", order["order_number"])
        flash(f"Order {order['order_number']} moved to Trash.", "success")
        return redirect(url_for("client_detail", client_id=order["client_id"]))

    # ------------------------------------------------------------------
    # Client PDF (A4, NO CAD or STL information)
    # ------------------------------------------------------------------
    @app.route("/orders/<int:order_id>/pdf")
    @login_required
    def order_pdf(order_id: int):
        db = get_db()
        order = db.execute(
            """
            SELECT o.*, c.name AS client_name
            FROM orders o
            JOIN clients c ON c.id = o.client_id
            WHERE o.id = ? AND o.deleted_at IS NULL
            """,
            (order_id,),
        ).fetchone()
        if not order:
            abort(404)

        items = db.execute(
            """
            SELECT oi.remark, d.name, d.weight_grams, d.width_mm, d.image_filename
            FROM order_items oi
            JOIN designs d ON d.id = oi.design_id
            WHERE oi.order_id = ?
            ORDER BY oi.id ASC
            """,
            (order_id,),
        ).fetchall()

        buf = io.BytesIO()
        doc = SimpleDocTemplate(
            buf, pagesize=A4,
            leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=15 * mm,
            title=f"{app.config['BUSINESS_NAME']} - {order['order_number']}",
        )
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle("ShopTitle", parent=styles["Heading1"], fontSize=18, leading=22, textColor=colors.HexColor("#1f2937"), spaceAfter=4)
        meta_style = ParagraphStyle("OrderMeta", parent=styles["Normal"], fontSize=10, leading=14, textColor=colors.HexColor("#374151"))
        cell_style = ParagraphStyle("CellText", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#111827"))
        header_style = ParagraphStyle("HeaderText", parent=styles["Normal"], fontSize=9, leading=12, fontName="Helvetica-Bold", textColor=colors.white)

        date_str = str(order["created_at"])[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        story = [
            Paragraph(app.config["BUSINESS_NAME"], title_style),
            Paragraph(f"<b>Order:</b> {order['order_number']} &nbsp;&nbsp;|&nbsp;&nbsp; <b>Client:</b> {order['client_name']} &nbsp;&nbsp;|&nbsp;&nbsp; <b>Date:</b> {date_str}", meta_style),
            Spacer(1, 8 * mm),
        ]
        if not items:
            story.append(Paragraph("No designs selected for this order.", meta_style))
        else:
            table_data = [[
                Paragraph("Image", header_style), Paragraph("Design Name", header_style),
                Paragraph("Weight", header_style), Paragraph("Width", header_style), Paragraph("Remark", header_style),
            ]]
            for item in items:
                img_bytes = _read_media_bytes("images", item["image_filename"])
                img_cell = RLImage(io.BytesIO(img_bytes), width=24 * mm, height=24 * mm, kind="proportional") if img_bytes else Paragraph("-", cell_style)
                table_data.append([
                    img_cell, Paragraph(item["name"], cell_style),
                    Paragraph(f"{item['weight_grams']:.2f} g", cell_style),
                    Paragraph(f"{item['width_mm']:.2f} mm", cell_style),
                    Paragraph(item["remark"] or "-", cell_style),
                ])
            table = Table(table_data, colWidths=[28 * mm, 44 * mm, 24 * mm, 24 * mm, 60 * mm], repeatRows=1)
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (0, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f9fafb")]),
                ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]))
            story.append(table)

        doc.build(story)
        buf.seek(0)
        filename = secure_filename(f"{order['order_number']}_{order['client_name']}.pdf") or "order.pdf"
        return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)

    # ------------------------------------------------------------------
    # STL Downloads (Admin only)
    # ------------------------------------------------------------------
    @app.route("/orders/<int:order_id>/items/<int:item_id>/stl")
    @login_required
    def order_item_stl(order_id: int, item_id: int):
        row = get_db().execute(
            """
            SELECT d.stl_filename, d.original_stl_name, d.name AS design_name
            FROM order_items oi
            JOIN designs d ON d.id = oi.design_id
            WHERE oi.id = ? AND oi.order_id = ?
            """,
            (item_id, order_id),
        ).fetchone()
        if not row or not row["stl_filename"]:
            abort(404)

        if row["stl_filename"].startswith("multi:"):
            parts = json.loads(row["stl_filename"][6:])
            download_name = secure_filename(f"{row['design_name']}_STL.zip") or row["original_stl_name"]
            tmp_dir = tempfile.mkdtemp()
            out_zip = Path(tmp_dir) / "design_stl.zip"
            with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                for p in parts:
                    p_tmp = Path(tmp_dir) / p["f"]
                    local_p = Path(app.config["STL_DIR"]) / p["f"]
                    if local_p.exists():
                        zf.write(local_p, arcname=p["n"])
                    elif gdrive is not None and gdrive.stream_to_file("stl", p["f"], p_tmp):
                        zf.write(p_tmp, arcname=p["n"])
                        p_tmp.unlink(missing_ok=True)

            def _stream_multi():
                try:
                    with open(out_zip, "rb") as fh:
                        while True:
                            chunk = fh.read(1024 * 1024)
                            if not chunk:
                                break
                            yield chunk
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

            return Response(
                _stream_multi(),
                mimetype="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
            )

        if row["stl_filename"].lower().endswith(".zip"):
            download_name = secure_filename(f"{row['design_name']}_STL.zip") or row["original_stl_name"]
            mime = "application/zip"
        else:
            download_name = secure_filename(f"{row['design_name']}.stl") or row["original_stl_name"]
            mime = "application/octet-stream"

        local_path = Path(app.config["STL_DIR"]) / row["stl_filename"]
        if local_path.exists():
            return send_file(local_path, mimetype=mime, as_attachment=True, download_name=download_name)

        if gdrive is not None:
            gen = gdrive.iter_chunks("stl", row["stl_filename"])
            if gen is None:
                abort(404)
            return Response(
                gen,
                mimetype=mime,
                headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
            )

        abort(404)

    @app.route("/orders/<int:order_id>/stl.zip")
    @login_required
    def order_stl_zip(order_id: int):
        db = get_db()
        order = db.execute("SELECT id, order_number FROM orders WHERE id = ? AND deleted_at IS NULL", (order_id,)).fetchone()
        if not order:
            abort(404)

        rows = db.execute(
            """
            SELECT oi.id AS item_id, d.name AS design_name, d.stl_filename, d.original_stl_name
            FROM order_items oi
            JOIN designs d ON d.id = oi.design_id
            WHERE oi.order_id = ?
            ORDER BY oi.id ASC
            """,
            (order_id,),
        ).fetchall()
        if not rows:
            flash("No designs in this order to download.", "error")
            return redirect(url_for("order_detail", order_id=order_id))

        tmp_dir = tempfile.mkdtemp()
        out_zip_path = Path(tmp_dir) / "order_stl.zip"
        used_names: set[str] = set()
        try:
            with zipfile.ZipFile(out_zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for row in rows:
                    base = secure_filename(row["design_name"]) or Path(row["original_stl_name"]).stem or "design"
                    if row["stl_filename"].startswith("multi:"):
                        parts = json.loads(row["stl_filename"][6:])
                        for p in parts:
                            p_stem = secure_filename(Path(p["n"]).stem) or base
                            candidate = f"{p_stem}.stl"
                            counter = 2
                            while candidate.lower() in used_names:
                                candidate = f"{p_stem}_{counter}.stl"
                                counter += 1
                            used_names.add(candidate.lower())
                            local_p = Path(app.config["STL_DIR"]) / p["f"]
                            p_tmp = Path(tmp_dir) / p["f"]
                            if local_p.exists():
                                zf.write(local_p, arcname=candidate)
                            elif gdrive is not None and gdrive.stream_to_file("stl", p["f"], p_tmp):
                                zf.write(p_tmp, arcname=candidate)
                                p_tmp.unlink(missing_ok=True)
                        continue

                    local_path = Path(app.config["STL_DIR"]) / row["stl_filename"]
                    src_file = local_path
                    is_tmp_dl = False
                    if not src_file.exists() and gdrive is not None:
                        tmp_target = Path(tmp_dir) / row["stl_filename"]
                        if not gdrive.stream_to_file("stl", row["stl_filename"], tmp_target):
                            continue
                        src_file = tmp_target
                        is_tmp_dl = True
                    if not src_file.exists():
                        continue

                    if row["stl_filename"].lower().endswith(".zip"):
                        with zipfile.ZipFile(src_file, "r") as part_zf:
                            for part_info in part_zf.infolist():
                                if part_info.is_dir():
                                    continue
                                part_stem = secure_filename(Path(part_info.filename).stem) or base
                                candidate = f"{part_stem}.stl"
                                counter = 2
                                while candidate.lower() in used_names:
                                    candidate = f"{part_stem}_{counter}.stl"
                                    counter += 1
                                used_names.add(candidate.lower())
                                with part_zf.open(part_info, "r") as sf, zf.open(candidate, "w") as df:
                                    shutil.copyfileobj(sf, df, 1024 * 1024)
                    else:
                        candidate = f"{base}.stl"
                        counter = 2
                        while candidate.lower() in used_names:
                            candidate = f"{base}_{counter}.stl"
                            counter += 1
                        used_names.add(candidate.lower())
                        zf.write(src_file, arcname=candidate)
                    if is_tmp_dl:
                        src_file.unlink(missing_ok=True)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

        zip_name = secure_filename(f"{order['order_number']}_stl.zip") or "order_stl.zip"

        def _stream_order_zip():
            try:
                with open(out_zip_path, "rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        yield chunk
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        return Response(
            _stream_order_zip(),
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{zip_name}"'},
        )

    return app


if os.environ.get("VERCEL"):
    app = create_app()


if __name__ == "__main__":
    application = create_app()
    application.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
