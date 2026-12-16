import io
import os
import re
from pathlib import Path

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None
    dict_row = None

try:
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
except ImportError:  # pragma: no cover
    Credentials = None
    build = None
    MediaIoBaseDownload = None
    MediaIoBaseUpload = None


class _PgCursorProxy:
    def __init__(self, cur, lastrowid=None):
        self._cur = cur
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class PostgresDBWrapper:
    """Thin wrapper around psycopg so sqlite-style ? queries and lastrowid work unchanged."""

    def __init__(self, database_url: str):
        if psycopg is None:
            raise RuntimeError("psycopg is required when DATABASE_URL is set.")
        self._conn = psycopg.connect(database_url, row_factory=dict_row)

    def execute(self, sql: str, params=()):
        pg_sql = sql.replace("?", "%s")
        is_insert = bool(re.match(r"^\s*INSERT\s+INTO\s+", pg_sql, flags=re.IGNORECASE))
        has_returning = bool(re.search(r"\bRETURNING\b", pg_sql, flags=re.IGNORECASE))

        if is_insert and not has_returning:
            pg_sql = pg_sql.rstrip().rstrip(";") + " RETURNING id"
            cur = self._conn.execute(pg_sql, tuple(params))
            row = cur.fetchone()
            return _PgCursorProxy(cur, lastrowid=(row["id"] if row else None))

        cur = self._conn.execute(pg_sql, tuple(params))
        return _PgCursorProxy(cur)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def init_postgres_db(database_url: str) -> None:
    if psycopg is None:
        raise RuntimeError("psycopg is required when DATABASE_URL is set.")
    with psycopg.connect(database_url) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS designs (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                weight_grams DOUBLE PRECISION NOT NULL,
                width_mm DOUBLE PRECISION NOT NULL,
                image_filename TEXT NOT NULL,
                stl_filename TEXT NOT NULL,
                original_stl_name TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );

            CREATE TABLE IF NOT EXISTS clients (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );

            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
                order_number TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );

            CREATE TABLE IF NOT EXISTS order_items (
                id SERIAL PRIMARY KEY,
                order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                design_id INTEGER NOT NULL REFERENCES designs(id) ON DELETE CASCADE,
                remark TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')
            );
            """
        )
        conn.commit()


class GDriveStorage:
    """Google Drive file storage backend for images, STLs, and Inbox sync."""

    SCOPES = ["https://www.googleapis.com/auth/drive"]

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, root_name: str = "JND Studio Cloud"):
        if Credentials is None or build is None:
            raise RuntimeError("google-api-python-client and google-auth-oauthlib are required for Google Drive.")
        self._creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=self.SCOPES,
        )
        self._service = build("drive", "v3", credentials=self._creds, cache_discovery=False)
        self._root_name = root_name
        self._folders: dict[str, str] | None = None

    def _ensure_folder(self, name: str, parent_id: str | None = None) -> str:
        safe_name = name.replace("'", "\\'")
        q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if parent_id:
            q += f" and '{parent_id}' in parents"
        res = self._service.files().list(q=q, spaces="drive", fields="files(id, name)", pageSize=1).execute()
        files = res.get("files", [])
        if files:
            return files[0]["id"]
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        if parent_id:
            meta["parents"] = [parent_id]
        created = self._service.files().create(body=meta, fields="id").execute()
        return created["id"]

    def _folder_id(self, kind: str) -> str:
        if self._folders is None:
            root_id = os.environ.get("GDRIVE_ROOT_FOLDER_ID") or self._ensure_folder(self._root_name)
            self._folders = {
                "root": root_id,
                "images": self._ensure_folder("images", root_id),
                "stl": self._ensure_folder("stl", root_id),
                "inbox": self._ensure_folder("Inbox", root_id),
            }
        return self._folders[kind]

    def _find_file_id(self, kind: str, filename: str) -> str | None:
        parent_id = self._folder_id(kind)
        safe_name = filename.replace("'", "\\'")
        q = f"name = '{safe_name}' and '{parent_id}' in parents and trashed = false"
        res = self._service.files().list(q=q, spaces="drive", fields="files(id)", pageSize=1).execute()
        files = res.get("files", [])
        return files[0]["id"] if files else None

    def save_bytes(self, kind: str, filename: str, data: bytes, mime_type: str = "application/octet-stream") -> None:
        parent_id = self._folder_id(kind)
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=len(data) > 5 * 1024 * 1024)
        self._service.files().create(
            body={"name": filename, "parents": [parent_id]},
            media_body=media,
            fields="id",
        ).execute()

    def read_bytes(self, kind: str, filename: str) -> bytes | None:
        file_id = self._find_file_id(kind, filename)
        if not file_id:
            return None
        return self.download_by_id(file_id)

    def delete_file(self, kind: str, filename: str) -> None:
        file_id = self._find_file_id(kind, filename)
        if file_id:
            self.delete_by_id(file_id)

    def download_by_id(self, file_id: str) -> bytes:
        req = self._service.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def delete_by_id(self, file_id: str) -> None:
        try:
            self._service.files().delete(fileId=file_id).execute()
        except Exception:
            pass

    def walk_inbox(self) -> tuple[dict[str, list[dict]], dict[str, list[str]]]:
        """Recursively list design folders inside JND Studio Cloud/Inbox (or any custom subfolder of JND Studio Cloud)."""
        inbox_id = self._folder_id("inbox")
        root_id = self._folder_id("root")
        folders: dict[str, list[dict]] = {}
        folder_docs: dict[str, list[str]] = {}

        def _walk(parent_id: str, prefix: str, skip_system: bool = False) -> None:
            page_token = None
            while True:
                res = (
                    self._service.files()
                    .list(
                        q=f"'{parent_id}' in parents and trashed = false",
                        spaces="drive",
                        fields="nextPageToken, files(id, name, mimeType, size)",
                        pageSize=200,
                        pageToken=page_token,
                    )
                    .execute()
                )
                for item in res.get("files", []):
                    name = item["name"]
                    if name.startswith(".") or name.lower() in {"thumbs.db", "desktop.ini"}:
                        continue
                    if skip_system and name.lower() in {"images", "stl", "inbox"}:
                        continue
                    if item["mimeType"] == "application/vnd.google-apps.folder":
                        sub_prefix = f"{prefix}/{name}" if prefix else name
                        _walk(item["id"], sub_prefix, False)
                    elif prefix:
                        ext = Path(name).suffix.lower()
                        if ext in {".pdf", ".txt"}:
                            folder_docs.setdefault(prefix, []).append(name)
                        else:
                            folders.setdefault(prefix, []).append(
                                {
                                    "id": item["id"],
                                    "name": name,
                                    "size": int(item.get("size") or 0),
                                }
                            )
                page_token = res.get("nextPageToken")
                if not page_token:
                    break

        _walk(inbox_id, "", False)
        if not folders:
            _walk(root_id, "", True)
        return folders, folder_docs
