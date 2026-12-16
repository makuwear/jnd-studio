import functools
import io
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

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

from cloud_backends import GDriveStorage, PostgresDBWrapper, init_postgres_db

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_STL_EXTENSIONS = {".stl"}
MAX_IMAGE_DIMENSION = 1200
MAX_REMARK_LENGTH = 500
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 5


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
            img.save(dest_path, format="JPEG", quality=88, optimize=True)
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

    data_dir = Path(
        (test_config or {}).get("DATA_DIR")
        or os.environ.get("DATA_DIR")
        or Path(__file__).resolve().parent / "data"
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
    data_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    stl_dir.mkdir(parents=True, exist_ok=True)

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
        DB_PATH=str(data_dir / "catalog.db"),
        DATABASE_URL=database_url,
        BUSINESS_NAME=business_name,
        ADMIN_PASSWORD_HASH=generate_password_hash(raw_password),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=https_enabled,
    )
    if test_config:
        for k, v in test_config.items():
            if k not in {"ADMIN_PASSWORD", "DATA_DIR", "HTTPS"}:
                app.config[k] = v

    # In-memory failed login tracker: {ip: [timestamps]}
    failed_logins: dict[str, list[float]] = {}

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

    def init_db() -> None:
        if app.config["DATABASE_URL"]:
            init_postgres_db(app.config["DATABASE_URL"])
            return
        conn = sqlite3.connect(app.config["DB_PATH"])
        try:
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
                """
            )
            conn.commit()
        finally:
            conn.close()

    init_db()

    def get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    def _sync_to_cloud(kind: str, filename: str, local_path: Path) -> None:
        if gdrive is not None and local_path.exists():
            mime = "image/jpeg" if kind == "images" else "application/octet-stream"
            gdrive.save_bytes(kind, filename, local_path.read_bytes(), mime_type=mime)
            if kind == "stl":
                _remove_file_quietly(local_path)

    def _read_media_bytes(kind: str, filename: str) -> bytes | None:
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
        base_dir = Path(app.config["IMAGES_DIR"] if kind == "images" else app.config["STL_DIR"])
        _remove_file_quietly(base_dir / filename)
        if gdrive is not None:
            gdrive.delete_file(kind, filename)

    @app.context_processor
    def inject_globals() -> dict:
        return {
            "csrf_token": get_csrf_token,
            "business_name": app.config["BUSINESS_NAME"],
            "is_authenticated": bool(session.get("authenticated")),
            "gdrive_enabled": gdrive is not None,
        }

    @app.before_request
    def csrf_protect() -> None:
        if request.method == "POST":
            session_token = session.get("csrf_token")
            submitted = request.form.get("csrf_token") or request.headers.get("X-CSRFToken")
            if not session_token or not submitted or not secrets.compare_digest(session_token, submitted):
                abort(400, description="Invalid or missing CSRF token.")

    @app.errorhandler(RequestEntityTooLarge)
    def handle_file_too_large(_err):
        flash("Upload exceeds the 2 GB limit.", "error")
        return redirect(request.referrer or url_for("designs_list")), 413

    def login_required(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("authenticated"):
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            return view(*args, **kwargs)

        return wrapped

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("authenticated"):
            return redirect(url_for("designs_list"))

        next_url = request.args.get("next") or request.form.get("next") or ""
        ip = request.remote_addr or "unknown"
        now = time.time()
        attempts = [t for t in failed_logins.get(ip, []) if now - t < LOGIN_WINDOW_SECONDS]
        failed_logins[ip] = attempts

        if request.method == "POST":
            if len(attempts) >= LOGIN_MAX_ATTEMPTS:
                flash("Too many failed login attempts. Please wait 5 minutes and try again.", "error")
                return render_template("login.html", next_url=next_url), 429

            password = request.form.get("password", "")
            if check_password_hash(app.config["ADMIN_PASSWORD_HASH"], password):
                failed_logins.pop(ip, None)
                csrf_tok = session.get("csrf_token") or secrets.token_urlsafe(32)
                session.clear()
                session["authenticated"] = True
                session["csrf_token"] = csrf_tok
                if is_safe_redirect_url(next_url):
                    return redirect(next_url)
                return redirect(url_for("designs_list"))

            attempts.append(now)
            failed_logins[ip] = attempts
            remaining = max(0, LOGIN_MAX_ATTEMPTS - len(attempts))
            if remaining == 0:
                flash("Too many failed login attempts. Please wait 5 minutes and try again.", "error")
                return render_template("login.html", next_url=next_url), 429
            flash(f"Incorrect password. {remaining} attempt(s) remaining.", "error")
            return render_template("login.html", next_url=next_url), 401

        return render_template("login.html", next_url=next_url)

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout():
        session.clear()
        flash("You have been logged out.", "success")
        return redirect(url_for("login"))

    @app.route("/manifest.json")
    def pwa_manifest():
        return jsonify(
            {
                "name": app.config["BUSINESS_NAME"],
                "short_name": app.config["BUSINESS_NAME"],
                "start_url": "/",
                "display": "standalone",
                "background_color": "#f7f6f2",
                "theme_color": "#161615",
                "icons": [
                    {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }
        )

    @app.route("/sw.js")
    def pwa_sw():
        js = "self.addEventListener('fetch', function(e) {});\n"
        return Response(js, mimetype="application/javascript")

    @app.route("/")
    @login_required
    def index():
        return redirect(url_for("designs_list"))

    # ------------------------------------------------------------------
    # Protected Media
    # ------------------------------------------------------------------
    @app.route("/images/<path:filename>")
    @login_required
    def serve_image(filename: str):
        safe = secure_filename(filename)
        if not safe or safe != filename:
            abort(404)
        local_path = Path(app.config["IMAGES_DIR"]) / safe
        if local_path.exists():
            return send_from_directory(app.config["IMAGES_DIR"], safe)
        data = _read_media_bytes("images", safe)
        if data is None:
            abort(404)
        return send_file(io.BytesIO(data), mimetype="image/jpeg")

    # ------------------------------------------------------------------
    # Filtering helper
    # ------------------------------------------------------------------
    def _query_filtered_designs(args):
        q = (args.get("q") or "").strip()
        w_min_raw = (args.get("weight_min") or "").strip()
        w_max_raw = (args.get("weight_max") or "").strip()
        width_min_raw = (args.get("width_min") or "").strip()
        width_max_raw = (args.get("width_max") or "").strip()

        clauses = []
        params = []
        filter_error = None

        if q:
            clauses.append("LOWER(name) LIKE ?")
            params.append(f"%{q.lower()}%")

        try:
            w_min = _parse_optional_float(w_min_raw, "Min weight")
            w_max = _parse_optional_float(w_max_raw, "Max weight")
            width_min = _parse_optional_float(width_min_raw, "Min width")
            width_max = _parse_optional_float(width_max_raw, "Max width")
        except ValueError as exc:
            filter_error = str(exc)
            w_min = w_max = width_min = width_max = None

        if w_min is not None:
            clauses.append("weight_grams >= ?")
            params.append(w_min)
        if w_max is not None:
            clauses.append("weight_grams <= ?")
            params.append(w_max)
        if width_min is not None:
            clauses.append("width_mm >= ?")
            params.append(width_min)
        if width_max is not None:
            clauses.append("width_mm <= ?")
            params.append(width_max)

        sql = "SELECT * FROM designs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC"

        designs = get_db().execute(sql, params).fetchall()
        filters = {
            "q": q,
            "weight_min": w_min_raw,
            "weight_max": w_max_raw,
            "width_min": width_min_raw,
            "width_max": width_max_raw,
        }
        return designs, filters, filter_error

    # ------------------------------------------------------------------
    # Designs CRUD
    # ------------------------------------------------------------------
    @app.route("/designs")
    @login_required
    def designs_list():
        designs, filters, filter_error = _query_filtered_designs(request.args)
        if filter_error:
            flash(filter_error, "error")
        return render_template("designs.html", designs=designs, filters=filters)

    def _extract_rar_to_dir(rar_path: Path, extract_dir: Path) -> None:
        unrar_candidates = [
            shutil.which("unrar"),
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ]
        unrar_bin = next((p for p in unrar_candidates if p and Path(p).exists()), None)

        sevenz_candidates = [
            shutil.which("7z"),
            r"C:\Program Files\7-Zip\7z.exe",
        ]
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

    def _import_folder_items(
        folders: dict[str, list[tuple[str, int, callable]]],
        folder_docs: dict[str, list[str]],
    ) -> tuple[list[dict], list[dict]]:
        imported: list[dict] = []
        skipped: list[dict] = []
        db = get_db()

        for folder_key, entries in sorted(folders.items()):
            # Only process folders that actually contain an image or STL file
            has_media = any(
                Path(fn).suffix.lower() in (ALLOWED_IMAGE_EXTENSIONS | ALLOWED_STL_EXTENSIONS)
                for fn, _, _ in entries
            )
            if not has_media:
                continue

            parts = folder_key.split("/")
            folder_name = parts[-1]
            # Collect metadata hints from sibling docs and ancestor folders (closest first)
            extra_texts: list[str] = list(folder_docs.get(folder_key, []))
            for depth in range(len(parts) - 1, 0, -1):
                anc_key = "/".join(parts[:depth])
                extra_texts.append(parts[depth - 1])
                extra_texts.extend(folder_docs.get(anc_key, []))

            created_files: list[Path] = []
            try:
                name, weight, width = parse_design_folder_name(folder_name, extra_texts)

                img_entry = None
                stl_entries = []
                for filename, size, reader in sorted(entries, key=lambda x: x[0].lower()):
                    ext = Path(filename).suffix.lower()
                    if ext in ALLOWED_IMAGE_EXTENSIONS and img_entry is None:
                        img_entry = (filename, size, reader)
                    elif ext in ALLOWED_STL_EXTENSIONS:
                        stl_entries.append((filename, size, reader))

                if not img_entry:
                    raise ValueError("No design image (PNG/JPG/WEBP) found in folder.")
                if not stl_entries:
                    raise ValueError("No .stl file found in folder.")
                if img_entry[1] > MAX_UPLOAD_BYTES or any(s[1] > MAX_UPLOAD_BYTES for s in stl_entries):
                    raise ValueError("File inside folder exceeds 2 GB limit.")

                img_bytes = img_entry[2]()
                image_uuid = f"{uuid.uuid4().hex}.jpg"
                image_path = Path(app.config["IMAGES_DIR"]) / image_uuid
                process_image_bytes(img_bytes, Path(img_entry[0]).suffix, image_path)
                created_files.append(image_path)

                if len(stl_entries) == 1:
                    stl_bytes = stl_entries[0][2]()
                    stl_uuid = f"{uuid.uuid4().hex}.stl"
                    stl_path = Path(app.config["STL_DIR"]) / stl_uuid
                    original_stl_name = save_stl_bytes(stl_bytes, Path(stl_entries[0][0]).name, stl_path)
                    created_files.append(stl_path)
                else:
                    stl_uuid = f"{uuid.uuid4().hex}.zip"
                    stl_path = Path(app.config["STL_DIR"]) / stl_uuid
                    used_arc: set[str] = set()
                    with zipfile.ZipFile(stl_path, "w", compression=zipfile.ZIP_DEFLATED) as part_zf:
                        for s_name, _, s_reader in stl_entries:
                            s_bytes = s_reader()
                            safe_part = _validate_stl_bytes(s_bytes, Path(s_name).name)
                            cand = safe_part
                            idx = 2
                            while cand.lower() in used_arc:
                                cand = f"{Path(safe_part).stem}_{idx}.stl"
                                idx += 1
                            used_arc.add(cand.lower())
                            part_zf.writestr(cand, s_bytes)
                    created_files.append(stl_path)
                    original_stl_name = f"{secure_filename(name) or 'design'}_STL.zip"

                _sync_to_cloud("images", image_uuid, image_path)
                _sync_to_cloud("stl", stl_uuid, stl_path)

                db.execute(
                    """
                    INSERT INTO designs (name, weight_grams, width_mm, image_filename, stl_filename, original_stl_name)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (name, weight, width, image_uuid, stl_uuid, original_stl_name),
                )
                db.commit()
                imported.append({"name": name, "weight": weight, "width": width})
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

        raw_folders, folder_docs = gdrive.walk_inbox()
        if not raw_folders:
            flash("No design folders found in Google Drive 'JND Studio Cloud/Inbox'.", "error")
            return redirect(url_for("design_bulk_upload"))

        folders: dict[str, list[tuple[str, int, callable]]] = {}
        for fkey, entries in raw_folders.items():
            folders[fkey] = [
                (e["name"], e["size"], lambda fid=e["id"]: gdrive.download_by_id(fid))
                for e in entries
            ]

        imported, skipped = _import_folder_items(folders, folder_docs)
        if imported:
            flash(f"Synced {len(imported)} design(s) from Google Drive.", "success")
        if skipped:
            flash(f"Skipped {len(skipped)} folder(s) from Google Drive. See details below.", "error")
        return render_template("bulk_upload.html", results={"imported": imported, "skipped": skipped})

    @app.route("/designs/bulk", methods=["GET", "POST"])
    @login_required
    def design_bulk_upload():
        results = None
        if request.method == "POST":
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

                        imported, skipped = _import_folder_items(folders, folder_docs)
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

                    imported, skipped = _import_folder_items(folders, folder_docs)

            results = {"imported": imported, "skipped": skipped}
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
            weight_raw = (request.form.get("weight_grams") or "").strip()
            width_raw = (request.form.get("width_mm") or "").strip()
            action = request.form.get("action") or "save"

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

                image_uuid = f"{uuid.uuid4().hex}.jpg"
                image_path = Path(app.config["IMAGES_DIR"]) / image_uuid
                validate_and_process_image(request.files.get("image"), image_path)
                created_files.append(image_path)

                stl_uuid = f"{uuid.uuid4().hex}.stl"
                stl_path = Path(app.config["STL_DIR"]) / stl_uuid
                original_stl_name = validate_and_save_stl(request.files.get("stl"), stl_path)
                created_files.append(stl_path)

                _sync_to_cloud("images", image_uuid, image_path)
                _sync_to_cloud("stl", stl_uuid, stl_path)

                db = get_db()
                _sync_to_cloud("images", image_uuid, image_path)
                _sync_to_cloud("stl", stl_uuid, stl_path)

                db.execute(
                    """
                    INSERT INTO designs (name, weight_grams, width_mm, image_filename, stl_filename, original_stl_name)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (name, weight, width, image_uuid, stl_uuid, original_stl_name),
                )
                db.commit()
            except ValueError as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                flash(str(exc), "error")
                return (
                    render_template(
                        "design_form.html",
                        design=None,
                        form_data={"name": name, "weight_grams": weight_raw, "width_mm": width_raw},
                    ),
                    400,
                )
            except Exception:
                for f in created_files:
                    _remove_file_quietly(f)
                flash("Failed to save design.", "error")
                return (
                    render_template(
                        "design_form.html",
                        design=None,
                        form_data={"name": name, "weight_grams": weight_raw, "width_mm": width_raw},
                    ),
                    500,
                )

            flash(f"Design '{name}' added.", "success")
            if action == "save_and_add":
                return redirect(url_for("design_new"))
            return redirect(url_for("designs_list"))

        return render_template("design_form.html", design=None, form_data={})

    @app.route("/designs/<int:design_id>/edit", methods=["GET", "POST"])
    @login_required
    def design_edit(design_id: int):
        db = get_db()
        design = db.execute("SELECT * FROM designs WHERE id = ?", (design_id,)).fetchone()
        if not design:
            abort(404)

        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            weight_raw = (request.form.get("weight_grams") or "").strip()
            width_raw = (request.form.get("width_mm") or "").strip()

            created_files: list[Path] = []
            files_to_delete_after_commit: list[Path] = []

            new_image_filename = design["image_filename"]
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
                    new_image_filename = f"{uuid.uuid4().hex}.jpg"
                    new_img_path = Path(app.config["IMAGES_DIR"]) / new_image_filename
                    validate_and_process_image(img_file, new_img_path)
                    created_files.append(new_img_path)
                    _sync_to_cloud("images", new_image_filename, new_img_path)
                    files_to_delete_after_commit.append(("images", design["image_filename"]))

                stl_file = request.files.get("stl")
                if stl_file and stl_file.filename:
                    new_stl_filename = f"{uuid.uuid4().hex}.stl"
                    new_stl_path = Path(app.config["STL_DIR"]) / new_stl_filename
                    new_original_stl_name = validate_and_save_stl(stl_file, new_stl_path)
                    created_files.append(new_stl_path)
                    _sync_to_cloud("stl", new_stl_filename, new_stl_path)
                    files_to_delete_after_commit.append(("stl", design["stl_filename"]))

                db.execute(
                    """
                    UPDATE designs
                    SET name = ?, weight_grams = ?, width_mm = ?,
                        image_filename = ?, stl_filename = ?, original_stl_name = ?
                    WHERE id = ?
                    """,
                    (
                        name,
                        weight,
                        width,
                        new_image_filename,
                        new_stl_filename,
                        new_original_stl_name,
                        design_id,
                    ),
                )
                db.commit()
            except ValueError as exc:
                for f in created_files:
                    _remove_file_quietly(f)
                flash(str(exc), "error")
                return (
                    render_template(
                        "design_form.html",
                        design=design,
                        form_data={"name": name, "weight_grams": weight_raw, "width_mm": width_raw},
                    ),
                    400,
                )
            except Exception:
                for f in created_files:
                    _remove_file_quietly(f)
                flash("Failed to update design.", "error")
                return (
                    render_template(
                        "design_form.html",
                        design=design,
                        form_data={"name": name, "weight_grams": weight_raw, "width_mm": width_raw},
                    ),
                    500,
                )

            for kind, old_name in files_to_delete_after_commit:
                _delete_media(kind, old_name)

            flash(f"Design '{name}' updated.", "success")
            return redirect(url_for("designs_list"))

        return render_template("design_form.html", design=design, form_data=dict(design))

    @app.route("/designs/<int:design_id>/delete", methods=["POST"])
    @login_required
    def design_delete(design_id: int):
        db = get_db()
        design = db.execute("SELECT * FROM designs WHERE id = ?", (design_id,)).fetchone()
        if not design:
            abort(404)

        db.execute("DELETE FROM designs WHERE id = ?", (design_id,))
        db.commit()

        _delete_media("images", design["image_filename"])
        _delete_media("stl", design["stl_filename"])

        flash(f"Design '{design['name']}' deleted.", "success")
        return redirect(url_for("designs_list"))

    # ------------------------------------------------------------------
    # Clients CRUD
    # ------------------------------------------------------------------
    @app.route("/clients")
    @login_required
    def clients_list():
        db = get_db()
        clients = db.execute(
            """
            SELECT c.*, COUNT(o.id) AS order_count
            FROM clients c
            LEFT JOIN orders o ON o.client_id = c.id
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
            phone = (request.form.get("phone") or "").strip()
            notes = (request.form.get("notes") or "").strip()
            if not name:
                flash("Client name is required.", "error")
                return (
                    render_template(
                        "client_form.html",
                        form_data={"name": name, "phone": phone, "notes": notes},
                    ),
                    400,
                )
            db = get_db()
            cur = db.execute(
                "INSERT INTO clients (name, phone, notes) VALUES (?, ?, ?)",
                (name, phone, notes),
            )
            db.commit()
            flash(f"Client '{name}' added.", "success")
            return redirect(url_for("client_detail", client_id=cur.lastrowid))

        return render_template("client_form.html", form_data={})

    @app.route("/clients/<int:client_id>")
    @login_required
    def client_detail(client_id: int):
        db = get_db()
        client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
        if not client:
            abort(404)
        orders = db.execute(
            """
            SELECT o.*, COUNT(oi.id) AS item_count
            FROM orders o
            LEFT JOIN order_items oi ON oi.order_id = o.id
            WHERE o.client_id = ?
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
        client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
        if not client:
            abort(404)
        db.execute("DELETE FROM clients WHERE id = ?", (client_id,))
        db.commit()
        flash(f"Client '{client['name']}' deleted.", "success")
        return redirect(url_for("clients_list"))

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------
    @app.route("/clients/<int:client_id>/orders/new", methods=["POST"])
    @login_required
    def order_create(client_id: int):
        db = get_db()
        client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
        if not client:
            abort(404)

        temp_number = f"TMP-{uuid.uuid4().hex[:12]}"
        cur = db.execute(
            "INSERT INTO orders (client_id, order_number) VALUES (?, ?)",
            (client_id, temp_number),
        )
        order_id = cur.lastrowid
        order_number = f"ORD-{order_id:04d}"
        db.execute("UPDATE orders SET order_number = ? WHERE id = ?", (order_number, order_id))
        db.commit()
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
            SELECT o.*, c.name AS client_name, c.phone AS client_phone
            FROM orders o
            JOIN clients c ON c.id = o.client_id
            WHERE o.id = ?
            """,
            (order_id,),
        ).fetchone()
        if not order:
            abort(404)

        selected_items = db.execute(
            """
            SELECT oi.id AS item_id, oi.remark, oi.design_id,
                   d.name, d.weight_grams, d.width_mm, d.image_filename, d.original_stl_name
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

        return render_template(
            "order_detail.html",
            order=order,
            selected_items=selected_items,
            selected_design_ids=selected_design_ids,
            designs=designs,
            filters=filters,
        )

    @app.route("/orders/<int:order_id>/add", methods=["POST"])
    @login_required
    def order_add_item(order_id: int):
        db = get_db()
        order = db.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            abort(404)

        design_id = request.form.get("design_id", type=int)
        design = db.execute("SELECT id, name FROM designs WHERE id = ?", (design_id,)).fetchone()
        if not design:
            abort(404)

        remark = (request.form.get("remark") or "").strip()
        if len(remark) > MAX_REMARK_LENGTH:
            flash(f"Remark cannot exceed {MAX_REMARK_LENGTH} characters.", "error")
            return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

        db.execute(
            "INSERT INTO order_items (order_id, design_id, remark) VALUES (?, ?, ?)",
            (order_id, design_id, remark),
        )
        db.commit()
        flash(f"Added '{design['name']}' to order.", "success")
        return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

    @app.route("/orders/<int:order_id>/items/<int:item_id>/update", methods=["POST"])
    @login_required
    def order_update_item(order_id: int, item_id: int):
        db = get_db()
        item = db.execute(
            "SELECT id FROM order_items WHERE id = ? AND order_id = ?",
            (item_id, order_id),
        ).fetchone()
        if not item:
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
        item = db.execute(
            "SELECT id FROM order_items WHERE id = ? AND order_id = ?",
            (item_id, order_id),
        ).fetchone()
        if not item:
            abort(404)

        db.execute("DELETE FROM order_items WHERE id = ?", (item_id,))
        db.commit()
        flash("Design removed from order.", "success")
        return redirect(url_for("order_detail", order_id=order_id, **_filter_redirect_params(request.form)))

    @app.route("/orders/<int:order_id>/delete", methods=["POST"])
    @login_required
    def order_delete(order_id: int):
        db = get_db()
        order = db.execute("SELECT id, client_id, order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not order:
            abort(404)
        client_id = order["client_id"]
        db.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        db.commit()
        flash(f"Order {order['order_number']} deleted.", "success")
        return redirect(url_for("client_detail", client_id=client_id))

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
            WHERE o.id = ?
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
            buf,
            pagesize=A4,
            leftMargin=15 * mm,
            rightMargin=15 * mm,
            topMargin=15 * mm,
            bottomMargin=15 * mm,
            title=f"{app.config['BUSINESS_NAME']} - {order['order_number']}",
        )

        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            "ShopTitle",
            parent=styles["Heading1"],
            fontSize=18,
            leading=22,
            textColor=colors.HexColor("#1f2937"),
            spaceAfter=4,
        )
        meta_style = ParagraphStyle(
            "OrderMeta",
            parent=styles["Normal"],
            fontSize=10,
            leading=14,
            textColor=colors.HexColor("#374151"),
        )
        cell_style = ParagraphStyle(
            "CellText",
            parent=styles["Normal"],
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#111827"),
        )
        header_style = ParagraphStyle(
            "HeaderText",
            parent=styles["Normal"],
            fontSize=9,
            leading=12,
            fontName="Helvetica-Bold",
            textColor=colors.white,
        )

        date_str = str(order["created_at"])[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        story = [
            Paragraph(app.config["BUSINESS_NAME"], title_style),
            Paragraph(
                f"<b>Order:</b> {order['order_number']} &nbsp;&nbsp;|&nbsp;&nbsp; "
                f"<b>Client:</b> {order['client_name']} &nbsp;&nbsp;|&nbsp;&nbsp; "
                f"<b>Date:</b> {date_str}",
                meta_style,
            ),
            Spacer(1, 8 * mm),
        ]

        if not items:
            story.append(Paragraph("No designs selected for this order.", meta_style))
        else:
            table_data = [
                [
                    Paragraph("Image", header_style),
                    Paragraph("Design Name", header_style),
                    Paragraph("Weight", header_style),
                    Paragraph("Width", header_style),
                    Paragraph("Remark", header_style),
                ]
            ]
            for item in items:
                img_bytes = _read_media_bytes("images", item["image_filename"])
                if img_bytes:
                    img_cell = RLImage(io.BytesIO(img_bytes), width=24 * mm, height=24 * mm, kind="proportional")
                else:
                    img_cell = Paragraph("-", cell_style)

                table_data.append(
                    [
                        img_cell,
                        Paragraph(item["name"], cell_style),
                        Paragraph(f"{item['weight_grams']:.2f} g", cell_style),
                        Paragraph(f"{item['width_mm']:.2f} mm", cell_style),
                        Paragraph(item["remark"] or "-", cell_style),
                    ]
                )

            col_widths = [28 * mm, 44 * mm, 24 * mm, 24 * mm, 60 * mm]
            table = Table(table_data, colWidths=col_widths, repeatRows=1)
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("ALIGN", (0, 0), (0, -1), "CENTER"),
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f9fafb")]),
                        ("TOPPADDING", (0, 0), (-1, -1), 5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ]
                )
            )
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
        db = get_db()
        row = db.execute(
            """
            SELECT d.stl_filename, d.original_stl_name, d.name AS design_name
            FROM order_items oi
            JOIN designs d ON d.id = oi.design_id
            WHERE oi.id = ? AND oi.order_id = ?
            """,
            (item_id, order_id),
        ).fetchone()
        if not row:
            abort(404)

        stl_bytes = _read_media_bytes("stl", row["stl_filename"])
        if stl_bytes is None:
            abort(404)

        if row["stl_filename"].lower().endswith(".zip"):
            download_name = secure_filename(f"{row['design_name']}_STL.zip") or row["original_stl_name"]
            mime = "application/zip"
        else:
            download_name = secure_filename(f"{row['design_name']}.stl") or row["original_stl_name"]
            mime = "application/octet-stream"
        return send_file(io.BytesIO(stl_bytes), mimetype=mime, as_attachment=True, download_name=download_name)

    @app.route("/orders/<int:order_id>/stl.zip")
    @login_required
    def order_stl_zip(order_id: int):
        db = get_db()
        order = db.execute("SELECT id, order_number FROM orders WHERE id = ?", (order_id,)).fetchone()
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

        stl_dir_path = Path(app.config["STL_DIR"])
        zip_buf = io.BytesIO()
        used_names: set[str] = set()

        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for row in rows:
                src_bytes = _read_media_bytes("stl", row["stl_filename"])
                if src_bytes is None:
                    continue
                base = secure_filename(row["design_name"]) or Path(row["original_stl_name"]).stem or "design"
                if row["stl_filename"].lower().endswith(".zip"):
                    with zipfile.ZipFile(io.BytesIO(src_bytes), "r") as part_zf:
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
                            zf.writestr(candidate, part_zf.read(part_info))
                else:
                    candidate = f"{base}.stl"
                    counter = 2
                    while candidate.lower() in used_names:
                        candidate = f"{base}_{counter}.stl"
                        counter += 1
                    used_names.add(candidate.lower())
                    zf.writestr(candidate, src_bytes)

        zip_buf.seek(0)
        zip_name = secure_filename(f"{order['order_number']}_stl.zip") or "order_stl.zip"
        return send_file(zip_buf, mimetype="application/zip", as_attachment=True, download_name=zip_name)

    return app


if __name__ == "__main__":
    application = create_app()
    application.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
