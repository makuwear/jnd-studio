"""Versioned backups (30 daily + permanent monthly), SHA-256 checksums, and off-site S3/GitHub sync."""
import base64
import hashlib
import io
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import requests

try:
    import boto3
except ImportError:  # pragma: no cover
    boto3 = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def export_db_json(db) -> str:
    """Export all tables to a portable JSON string for cross-DB restore."""
    tables = {}
    for tbl in ("designs", "clients", "orders", "order_items", "uploaders", "audit_logs", "backup_runs"):
        try:
            rows = db.execute(f"SELECT * FROM {tbl} ORDER BY id ASC").fetchall()
            tables[tbl] = [dict(r) for r in rows]
        except Exception:
            tables[tbl] = []
    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "tables": tables,
    }
    return json.dumps(payload, indent=2, default=str)


def build_full_backup_zip(db, read_media_fn, db_path: Path | None = None) -> tuple[bytes, str, int]:
    """Build a complete backup ZIP with JSON export, SQLite DB, all media, and SHA-256 manifest."""
    buf = io.BytesIO()
    manifest: dict[str, str] = {}

    db_json = export_db_json(db).encode("utf-8")
    manifest["catalog_export.json"] = sha256_bytes(db_json)

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("catalog_export.json", db_json)
        if db_path and db_path.exists():
            db_bytes = db_path.read_bytes()
            zf.writestr("catalog.db", db_bytes)
            manifest["catalog.db"] = sha256_bytes(db_bytes)

        designs = db.execute("SELECT image_filename, original_image_filename, webp_filename, thumb_webp_filename, stl_filename FROM designs").fetchall()
        seen_img = set()
        seen_stl = set()
        for d in designs:
            for col in ("image_filename", "original_image_filename", "webp_filename", "thumb_webp_filename"):
                fname = d[col] if col in d.keys() else ""
                if fname and fname not in seen_img:
                    seen_img.add(fname)
                    data = read_media_fn("images", fname)
                    if data is not None:
                        arc = f"images/{fname}"
                        zf.writestr(arc, data)
                        manifest[arc] = sha256_bytes(data)

            stl_name = d["stl_filename"]
            if stl_name and stl_name not in seen_stl:
                seen_stl.add(stl_name)
                data = read_media_fn("stl", stl_name)
                if data is not None:
                    arc = f"stl/{stl_name}"
                    zf.writestr(arc, data)
                    manifest[arc] = sha256_bytes(data)

        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
        zf.writestr("MANIFEST_SHA256.json", manifest_bytes)

    zip_bytes = buf.getvalue()
    return zip_bytes, sha256_bytes(zip_bytes), len(manifest)


def run_versioned_backups(db, backup_root: Path, read_media_fn, db_path: Path | None = None) -> list[dict]:
    """Create daily (30 retained) + monthly (forever) backups across local, S3 (R2/B2), and GitHub."""
    now = datetime.now(timezone.utc)
    day_str = now.strftime("%Y%m%d_%H%M%S")
    month_str = now.strftime("%Y%m")
    zip_bytes, zip_sha, file_count = build_full_backup_zip(db, read_media_fn, db_path)
    results = []

    # 1. Local / Primary Hosting Disk (30 daily + permanent monthly)
    daily_dir = backup_root / "daily"
    monthly_dir = backup_root / "monthly"
    daily_dir.mkdir(parents=True, exist_ok=True)
    monthly_dir.mkdir(parents=True, exist_ok=True)

    daily_path = daily_dir / f"jnd_backup_{day_str}.zip"
    daily_path.write_bytes(zip_bytes)
    monthly_path = monthly_dir / f"jnd_monthly_{month_str}.zip"
    if not monthly_path.exists():
        monthly_path.write_bytes(zip_bytes)

    # Retain last 30 daily copies
    dailies = sorted(daily_dir.glob("jnd_backup_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in dailies[30:]:
        try:
            old.unlink()
        except OSError:
            pass
    results.append({"destination": "local_disk", "status": "ok", "checksum": zip_sha, "file_count": file_count})

    # 2. Non-Google S3-compatible Off-site (Cloudflare R2 / Backblaze B2)
    s3_endpoint = os.environ.get("S3_BACKUP_ENDPOINT", "").strip()
    s3_bucket = os.environ.get("S3_BACKUP_BUCKET", "").strip()
    s3_key = os.environ.get("S3_BACKUP_ACCESS_KEY", "").strip()
    s3_secret = os.environ.get("S3_BACKUP_SECRET_KEY", "").strip()
    if boto3 and s3_endpoint and s3_bucket and s3_key and s3_secret:
        try:
            s3 = boto3.client(
                "s3",
                endpoint_url=s3_endpoint,
                aws_access_key_id=s3_key,
                aws_secret_access_key=s3_secret,
            )
            s3.put_object(Bucket=s3_bucket, Key=f"daily/jnd_backup_{day_str}.zip", Body=zip_bytes)
            s3.put_object(Bucket=s3_bucket, Key=f"monthly/jnd_monthly_{month_str}.zip", Body=zip_bytes)
            results.append({"destination": "s3_r2_b2", "status": "ok", "checksum": zip_sha, "file_count": file_count})
        except Exception as exc:
            results.append({"destination": "s3_r2_b2", "status": "error", "checksum": zip_sha, "details": str(exc)})

    # 3. Private GitHub Repo DB Export (non-Google off-site DB backup)
    gh_token = os.environ.get("BACKUP_GITHUB_TOKEN", "").strip()
    gh_repo = os.environ.get("BACKUP_GITHUB_REPO", "").strip()
    if gh_token and gh_repo:
        try:
            db_json = export_db_json(db).encode("utf-8")
            api_url = f"https://api.github.com/repos/{gh_repo}/contents/backups/catalog_{day_str[:8]}.json"
            headers = {"Authorization": f"token {gh_token}", "Accept": "application/vnd.github+json"}
            existing = requests.get(api_url, headers=headers, timeout=15)
            payload = {
                "message": f"Daily DB backup {day_str}",
                "content": base64.b64encode(db_json).decode("ascii"),
            }
            if existing.status_code == 200:
                payload["sha"] = existing.json().get("sha")
            r = requests.put(api_url, headers=headers, json=payload, timeout=20)
            r.raise_for_status()
            results.append({"destination": "github_db", "status": "ok", "checksum": sha256_bytes(db_json), "file_count": 1})
        except Exception as exc:
            results.append({"destination": "github_db", "status": "error", "checksum": zip_sha, "details": str(exc)})

    return results
