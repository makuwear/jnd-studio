# How to Restore JND Studio From a Backup

If your Google account, hosting account, or computer is ever lost, you can restore your entire **JND Studio** website onto a brand-new host and new account in minutes.

## 1. Accounts & Keys to Save Safely Offline (Password Manager / Paper)
Write down and keep these values somewhere safe outside Google:
- `ADMIN_PASSWORD` — your admin login password
- `ADMIN_TOTP_SECRET` (or your Authenticator app backup codes) — your 2FA secret
- `SECRET_KEY` — Flask session signing key
- `DATABASE_URL` — PostgreSQL connection string (if using cloud Postgres)
- `GDRIVE_CLIENT_ID`, `GDRIVE_CLIENT_SECRET`, `GDRIVE_REFRESH_TOKEN` — Google Drive API keys
- `S3_BACKUP_ENDPOINT`, `S3_BACKUP_BUCKET`, `S3_BACKUP_ACCESS_KEY`, `S3_BACKUP_SECRET_KEY` — your non-Google backup (Cloudflare R2 or Backblaze B2)
- `BACKUP_GITHUB_TOKEN`, `BACKUP_GITHUB_REPO` — private GitHub repo for daily DB exports

## 2. What Is Inside Every Full Backup ZIP
Every backup downloaded from **Admin → Backups → Download full backup** (or saved to R2/B2/daily folder) contains:
- `catalog_export.json` — complete database export (designs, clients, orders, tags, uploaders)
- `catalog.db` — SQLite database file (when running locally)
- `images/` — all original high-resolution photos, WebP display images, and thumbnails
- `stl/` — all CAD `.stl` and multi-part `.zip` files
- `MANIFEST_SHA256.json` — SHA-256 checksum of every file for integrity verification

## 3. Restore Steps onto a New Computer or New Cloud Host
1. **Unzip** your latest `jnd_full_backup_YYYYMMDD_HHMMSS.zip` into a folder (e.g. `data/`).
2. **Verify checksums** (optional): check that files match `MANIFEST_SHA256.json`.
3. **Set up the app** on the new host (Render, Ubuntu VPS, or Windows PC):
   - Install dependencies: `pip install -r requirements.txt`
   - Copy `catalog.db`, `images/`, and `stl/` into your new `DATA_DIR` (or upload `images/` and `stl/` into a new Google Drive / cloud storage folder).
   - Set `ADMIN_PASSWORD`, `BUSINESS_NAME`, `HTTPS=1`, and `DATA_DIR`.
4. **Start the server**:
   - Cloud / Linux: `gunicorn --workers 2 --timeout 120 "app:create_app()"`
   - Windows PC: `python app.py`
5. **Log in** at `/login` and confirm all designs, clients, orders, and STL downloads work.
