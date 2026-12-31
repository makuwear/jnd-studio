import io
import os
import re
import tempfile
import threading
import time
from pathlib import Path
import requests

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None
    dict_row = None

try:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2.credentials import Credentials
except ImportError:  # pragma: no cover
    GoogleAuthRequest = None
    Credentials = None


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
        if Credentials is None:
            raise RuntimeError("google-auth is required for Google Drive.")
        self._creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=self.SCOPES,
        )
        self._lock = threading.RLock()
        self._root_name = root_name
        self._folders: dict[str, str] | None = None
        self._all_folders_map: dict[str, list[str]] = {}
        self._file_id_cache: dict[tuple[str, str], str] = {}
        self._inbox_cache: tuple[dict[str, list[dict]], dict[str, list[str]]] | None = None
        self._inbox_cache_ts: float = 0.0
        self._inbox_cache_path = Path(tempfile.gettempdir()) / "jnd_inbox_cache.json"
        self._img_cache_dir = Path(tempfile.gettempdir()) / "jnd_img_cache"
        self._img_cache_dir.mkdir(parents=True, exist_ok=True)

    def _access_token(self) -> str:
        with self._lock:
            if not self._creds.valid or not self._creds.token:
                self._creds.refresh(GoogleAuthRequest())
            return self._creds.token

    def _ensure_folder(self, name: str, parent_id: str | None = None) -> str:
        safe_name = name.replace("'", "\\'")
        q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        if parent_id:
            q += f" and '{parent_id}' in parents"
        tok = self._access_token()
        hdr = {"Authorization": f"Bearer {tok}"}
        res = requests.get(
            "https://www.googleapis.com/drive/v3/files",
            headers=hdr,
            params={"q": q, "spaces": "drive", "fields": "files(id, name)", "orderBy": "createdTime asc", "pageSize": 1},
            timeout=20,
        )
        res.raise_for_status()
        files = res.json().get("files", [])
        if files:
            return files[0]["id"]
        meta: dict[str, object] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        if parent_id:
            meta["parents"] = [parent_id]
        created = requests.post(
            "https://www.googleapis.com/drive/v3/files",
            headers={**hdr, "Content-Type": "application/json"},
            params={"fields": "id"},
            json=meta,
            timeout=20,
        )
        created.raise_for_status()
        return created.json()["id"]

    def _folder_id(self, kind: str) -> str:
        if self._folders is None:
            with self._lock:
                if self._folders is None:
                    root_id = os.environ.get("GDRIVE_ROOT_FOLDER_ID") or self._ensure_folder(self._root_name)
                    self._folders = {
                        "root": root_id,
                        "images": self._ensure_folder("images", root_id),
                        "stl": self._ensure_folder("stl", root_id),
                        "inbox": self._ensure_folder("Inbox", root_id),
                    }
        return self._folders[kind]

    def create_resumable_upload_url(
        self,
        rel_folder_parts: list[str],
        filename: str,
        mime_type: str,
        size: int,
        origin: str = "",
    ) -> str:
        """Create a pre-authenticated Google Drive resumable upload URL for direct browser upload."""
        parent_id = self._folder_id("inbox")
        for part in rel_folder_parts:
            clean = (part or "").strip()
            if clean:
                parent_id = self._ensure_folder(clean, parent_id)
        tok = self._access_token()
        headers = {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type or "application/octet-stream",
            "X-Upload-Content-Length": str(max(0, int(size))),
        }
        if origin:
            headers["Origin"] = origin
        init_resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id",
            headers=headers,
            json={"name": filename, "parents": [parent_id]},
            timeout=30,
        )
        init_resp.raise_for_status()
        return init_resp.headers["Location"]

    def _all_folder_ids(self, kind: str) -> list[str]:
        if kind not in {"images", "stl", "inbox"}:
            return [self._folder_id(kind)]
        if kind not in self._all_folders_map:
            root_id = self._folder_id("root")
            target_name = "Inbox" if kind == "inbox" else kind
            tok = self._access_token()
            resp = requests.get(
                "https://www.googleapis.com/drive/v3/files",
                headers={"Authorization": f"Bearer {tok}"},
                params={
                    "q": f"name = '{target_name}' and '{root_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                    "spaces": "drive",
                    "fields": "files(id)",
                    "orderBy": "createdTime asc",
                    "pageSize": 20,
                },
                timeout=20,
            )
            resp.raise_for_status()
            ids = [f["id"] for f in resp.json().get("files", [])]
            self._all_folders_map[kind] = ids or [self._folder_id(kind)]
        return self._all_folders_map[kind]

    def _find_file_id(self, kind: str, filename: str) -> str | None:
        cached = self._file_id_cache.get((kind, filename))
        if cached:
            return cached
        parent_ids = self._all_folder_ids(kind)
        safe_name = filename.replace("'", "\\'")
        parent_clause = " or ".join(f"'{pid}' in parents" for pid in parent_ids)
        q = f"name = '{safe_name}' and ({parent_clause}) and trashed = false"
        tok = self._access_token()
        resp = requests.get(
            "https://www.googleapis.com/drive/v3/files",
            headers={"Authorization": f"Bearer {tok}"},
            params={"q": q, "spaces": "drive", "fields": "files(id)", "pageSize": 1},
            timeout=20,
        )
        resp.raise_for_status()
        files = resp.json().get("files", [])
        if files:
            self._file_id_cache[(kind, filename)] = files[0]["id"]
            return files[0]["id"]
        return None

    def save_bytes(self, kind: str, filename: str, data: bytes, mime_type: str = "application/octet-stream") -> None:
        parent_id = self._folder_id(kind)
        tok = self._access_token()
        import json as _json
        boundary = f"jnd_{os.urandom(8).hex()}"
        meta_part = _json.dumps({"name": filename, "parents": [parent_id]}).encode("utf-8")
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
            + meta_part
            + f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode("utf-8")
            + data
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": f"multipart/related; boundary={boundary}"},
            data=body,
            timeout=120,
        )
        resp.raise_for_status()
        fid = resp.json().get("id")
        if fid:
            if len(self._file_id_cache) > 1000:
                self._file_id_cache.clear()
            self._file_id_cache[(kind, filename)] = fid
        if kind == "images":
            try:
                (self._img_cache_dir / filename).write_bytes(data)
            except Exception:
                pass

    def read_bytes(self, kind: str, filename: str) -> bytes | None:
        if kind == "images":
            cache_path = self._img_cache_dir / filename
            if cache_path.exists():
                try:
                    return cache_path.read_bytes()
                except Exception:
                    pass
        file_id = self._find_file_id(kind, filename)
        if not file_id:
            return None
        data = self.download_by_id(file_id)
        if kind == "images" and data:
            try:
                tmp = self._img_cache_dir / f".tmp_{os.getpid()}_{threading.get_ident()}_{filename}"
                tmp.write_bytes(data)
                tmp.replace(self._img_cache_dir / filename)
            except Exception:
                pass
        return data

    def delete_file(self, kind: str, filename: str) -> None:
        self._file_id_cache.pop((kind, filename), None)
        if kind == "images":
            try:
                (self._img_cache_dir / filename).unlink(missing_ok=True)
            except Exception:
                pass
        file_id = self._find_file_id(kind, filename)
        if file_id:
            self.delete_by_id(file_id)

    def download_by_id(self, file_id: str) -> bytes:
        tok = self._access_token()
        resp = requests.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers={"Authorization": f"Bearer {tok}"},
            params={"alt": "media"},
            timeout=120,
        )
        resp.raise_for_status()
        return resp.content

    def stream_by_id_to_file(self, file_id: str, dest_path: Path) -> None:
        """Stream any Drive file by ID directly to disk in 1 MB chunks (zero RAM spike)."""
        tok = self._access_token()
        with requests.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers={"Authorization": f"Bearer {tok}"},
            params={"alt": "media"},
            stream=True,
            timeout=180,
        ) as resp:
            resp.raise_for_status()
            with open(dest_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        fh.write(chunk)

    def save_file_path(self, kind: str, filename: str, src_path: Path, mime_type: str = "application/octet-stream") -> None:
        """Upload a local disk file to Google Drive via resumable HTTP chunks (zero RAM buffering)."""
        parent_id = self._folder_id(kind)
        tok = self._access_token()
        total = src_path.stat().st_size
        init_resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id",
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(total),
            },
            json={"name": filename, "parents": [parent_id]},
            timeout=30,
        )
        init_resp.raise_for_status()
        upload_url = init_resp.headers["Location"]
        chunk_size = 4 * 1024 * 1024
        offset = 0
        with open(src_path, "rb") as fh:
            while offset < total:
                chunk = fh.read(chunk_size)
                end = offset + len(chunk) - 1
                r = requests.put(
                    upload_url,
                    headers={
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{total}",
                    },
                    data=chunk,
                    timeout=120,
                )
                if r.status_code in (200, 201):
                    fid = r.json().get("id")
                    if fid:
                        self._file_id_cache[(kind, filename)] = fid
                    break
                if r.status_code != 308:
                    r.raise_for_status()
                offset += len(chunk)

    def stream_to_file(self, kind: str, filename: str, dest_path: Path) -> bool:
        """Stream a large file (e.g. 200 MB STL) directly to disk in 1 MB chunks (zero RAM spike)."""
        file_id = self._find_file_id(kind, filename)
        if not file_id:
            return False
        self.stream_by_id_to_file(file_id, dest_path)
        return True

    def iter_chunks(self, kind: str, filename: str, chunk_size: int = 1024 * 1024):
        """Yield 1 MB chunks directly from Google Drive to HTTP response (zero RAM buffering)."""
        file_id = self._find_file_id(kind, filename)
        if not file_id:
            return None
        tok = self._access_token()
        resp = requests.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers={"Authorization": f"Bearer {tok}"},
            params={"alt": "media"},
            stream=True,
            timeout=180,
        )
        resp.raise_for_status()

        def _gen():
            try:
                for chunk in resp.iter_content(chunk_size=chunk_size):
                    if chunk:
                        yield chunk
            finally:
                resp.close()

        return _gen()

    def delete_by_id(self, file_id: str) -> None:
        try:
            tok = self._access_token()
            requests.delete(
                f"https://www.googleapis.com/drive/v3/files/{file_id}",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=20,
            )
        except Exception:
            pass

    def copy_to_folder(self, file_id: str, kind: str, new_filename: str) -> str:
        """Server-side copy inside Google Drive (zero download/upload bandwidth and zero RAM)."""
        parent_id = self._folder_id(kind)
        tok = self._access_token()
        resp = requests.post(
            f"https://www.googleapis.com/drive/v3/files/{file_id}/copy",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            json={"name": new_filename, "parents": [parent_id]},
            timeout=30,
        )
        resp.raise_for_status()
        new_id = resp.json().get("id", "")
        if new_id:
            self._file_id_cache[(kind, new_filename)] = new_id
        return new_id

    def walk_inbox(self, force: bool = False) -> tuple[dict[str, list[dict]], dict[str, list[str]]]:
        """Fast bulk listing of design folders inside all JND Studio Cloud/Inbox folders (cached 10 min on disk)."""
        now = time.time()
        if not force and self._inbox_cache is not None and (now - self._inbox_cache_ts) < 600:
            return self._inbox_cache
        if not force and self._inbox_cache_path.exists():
            try:
                if (now - self._inbox_cache_path.stat().st_mtime) < 600:
                    import json as _json
                    cached_obj = _json.loads(self._inbox_cache_path.read_text(encoding="utf-8"))
                    self._inbox_cache = (cached_obj["folders"], cached_obj["docs"])
                    self._inbox_cache_ts = now
                    return self._inbox_cache
            except Exception:
                pass
        root_id = self._folder_id("root")
        tok = self._access_token()
        hdr = {"Authorization": f"Bearer {tok}"}

        all_items: list[dict] = []
        page_token = None
        while True:
            params: dict[str, str | int] = {
                "q": "trashed = false",
                "spaces": "drive",
                "fields": "nextPageToken, files(id, name, mimeType, size, parents)",
                "pageSize": 1000,
            }
            if page_token:
                params["pageToken"] = page_token
            res = requests.get("https://www.googleapis.com/drive/v3/files", headers=hdr, params=params, timeout=30)
            if res.status_code == 401:
                tok = self._access_token()
                hdr = {"Authorization": f"Bearer {tok}"}
                res = requests.get("https://www.googleapis.com/drive/v3/files", headers=hdr, params=params, timeout=30)
            res.raise_for_status()
            data = res.json()
            all_items.extend(data.get("files", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        children: dict[str, list[dict]] = {}
        inbox_ids: list[str] = []
        for it in all_items:
            for pid in it.get("parents") or []:
                children.setdefault(pid, []).append(it)
                if (
                    pid == root_id
                    and it.get("mimeType") == "application/vnd.google-apps.folder"
                    and (it.get("name") or "").strip().lower() == "inbox"
                ):
                    inbox_ids.append(it["id"])
        if not inbox_ids:
            inbox_ids = [self._folder_id("inbox")]

        folders: dict[str, list[dict]] = {}
        folder_docs: dict[str, list[str]] = {}

        def _walk_mem(parent_id: str, prefix: str, skip_system: bool = False) -> None:
            for item in children.get(parent_id, []):
                name = item["name"]
                if name.startswith(".") or name.lower() in {"thumbs.db", "desktop.ini"}:
                    continue
                if skip_system and name.lower() in {"images", "stl", "inbox"}:
                    continue
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    sub_prefix = f"{prefix}/{name}" if prefix else name
                    _walk_mem(item["id"], sub_prefix, False)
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

        for iid in inbox_ids:
            _walk_mem(iid, "", False)
        if not folders:
            _walk_mem(root_id, "", True)
        if folders:
            self._inbox_cache = (folders, folder_docs)
            self._inbox_cache_ts = time.time()
            try:
                import json as _json
                self._inbox_cache_path.write_text(
                    _json.dumps({"folders": folders, "docs": folder_docs}), encoding="utf-8"
                )
            except Exception:
                pass
        return folders, folder_docs
