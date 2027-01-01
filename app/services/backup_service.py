from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET
import zipfile

import httpx

from app.config import BARTENDER_TEMPLATES_DIR, DATA_DIR, DB_PATH, PROJECT_ROOT


logger = logging.getLogger(__name__)
_S3_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class R2BackupSettings:
    enabled: bool
    endpoint: str
    bucket: str
    region: str
    prefix: str
    access_key_id: str
    secret_access_key: str
    interval_minutes: int
    debounce_seconds: int
    retention_count: int

    @property
    def is_configured(self) -> bool:
        return bool(
            self.endpoint
            and self.bucket
            and self.access_key_id
            and self.secret_access_key
        )


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def get_r2_backup_settings() -> R2BackupSettings:
    endpoint = os.getenv("SHOPBRIDGE_R2_ENDPOINT", "").strip().rstrip("/")
    bucket = os.getenv("SHOPBRIDGE_R2_BUCKET", "").strip()
    region = os.getenv("SHOPBRIDGE_R2_REGION", "auto").strip() or "auto"
    prefix = os.getenv("SHOPBRIDGE_R2_PREFIX", "shopbridge-backups").strip().strip("/")
    access_key_id = os.getenv("SHOPBRIDGE_R2_ACCESS_KEY_ID", "").strip()
    secret_access_key = os.getenv("SHOPBRIDGE_R2_SECRET_ACCESS_KEY", "").strip()
    return R2BackupSettings(
        enabled=_env_bool("SHOPBRIDGE_BACKUP_ENABLED", True),
        endpoint=endpoint,
        bucket=bucket,
        region=region,
        prefix=prefix or "shopbridge-backups",
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        interval_minutes=_env_int("SHOPBRIDGE_BACKUP_INTERVAL_MINUTES", 15, minimum=1),
        debounce_seconds=_env_int("SHOPBRIDGE_BACKUP_DEBOUNCE_SECONDS", 30, minimum=5),
        retention_count=_env_int("SHOPBRIDGE_BACKUP_RETENTION_COUNT", 60, minimum=0),
    )


def resolve_sqlite_db_path() -> Path | None:
    """Return the active file-backed SQLite database path, or None if not file SQLite."""
    from app.db import engine

    url = engine.url
    if not str(url.drivername).startswith("sqlite"):
        return None
    db_name = url.database
    if not db_name or db_name == ":memory:":
        return DB_PATH if DB_PATH.exists() else None
    path = Path(db_name)
    if not path.is_absolute():
        path = (PROJECT_ROOT / path).resolve()
    return path


def _collect_table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("sales", "sale_items", "label_variants", "product_families", "tally_items", "pos_carts")
    existing = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    counts: dict[str, int] = {}
    for table in tables:
        if table in existing:
            row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            counts[table] = int(row[0]) if row else 0
    return counts


def create_verified_backup_zip(
    db_path: Path | None = None,
    *,
    include_settings: bool = True,
    include_templates: bool = True,
    templates_dir: Path | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Build a verified online SQLite hot-backup ZIP in memory without storing local backup files."""
    source_db = Path(db_path) if db_path is not None else resolve_sqlite_db_path()
    if source_db is None or not source_db.exists():
        raise BackupError("Active SQLite database file was not found.")

    tpl_dir = Path(templates_dir) if templates_dir is not None else BARTENDER_TEMPLATES_DIR

    with tempfile.TemporaryDirectory(prefix="sb_backup_") as tmp_dir_raw:
        tmp_dir = Path(tmp_dir_raw)
        snapshot_db = tmp_dir / "shopbridge.db"

        src_conn = sqlite3.connect(str(source_db), timeout=30.0)
        dst_conn = sqlite3.connect(str(snapshot_db), timeout=30.0)
        try:
            src_conn.backup(dst_conn, pages=256)
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()

        # Passively checkpoint live WAL if possible without blocking active readers/writers.
        try:
            ckpt_conn = sqlite3.connect(str(source_db), timeout=1.0)
            try:
                ckpt_conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            finally:
                ckpt_conn.close()
        except sqlite3.Error:
            pass

        verify_conn = sqlite3.connect(str(snapshot_db), timeout=15.0)
        try:
            check_row = verify_conn.execute("PRAGMA integrity_check").fetchone()
            if not check_row or str(check_row[0]).lower() != "ok":
                detail = check_row[0] if check_row else "unknown"
                raise BackupError(f"Backup SQLite integrity check failed: {detail}")
            counts = _collect_table_counts(verify_conn)
        finally:
            verify_conn.close()

        db_bytes_data = snapshot_db.read_bytes()
        db_sha256 = hashlib.sha256(db_bytes_data).hexdigest()

        settings_bytes_data: bytes | None = None
        settings_path = DATA_DIR / "settings.json"
        if include_settings and settings_path.exists():
            settings_bytes_data = settings_path.read_bytes()

        template_entries: list[tuple[str, bytes, str]] = []
        templates_bytes_total = 0
        if include_templates and tpl_dir.is_dir():
            for tpl_path in sorted(tpl_dir.glob("*.btw"), key=lambda p: p.name.lower()):
                if not tpl_path.is_file():
                    continue
                tpl_bytes = tpl_path.read_bytes()
                tpl_sha = hashlib.sha256(tpl_bytes).hexdigest()
                arcname = f"bartender_templates/{tpl_path.name}"
                template_entries.append((arcname, tpl_bytes, tpl_sha))
                templates_bytes_total += len(tpl_bytes)

        composite = hashlib.sha256()
        composite.update(f"db:{db_sha256}\n".encode("utf-8"))
        if settings_bytes_data is not None:
            composite.update(f"settings:{hashlib.sha256(settings_bytes_data).hexdigest()}\n".encode("utf-8"))
        for arcname, _tpl_bytes, tpl_sha in template_entries:
            composite.update(f"{arcname}:{tpl_sha}\n".encode("utf-8"))
        content_sha256 = composite.hexdigest()

        now_utc = datetime.now(timezone.utc)
        manifest: dict[str, Any] = {
            "app": "shopbridge",
            "created_at_utc": now_utc.isoformat(),
            "hostname": socket.gethostname(),
            "source_db_name": source_db.name,
            "db_bytes": len(db_bytes_data),
            "db_sha256": db_sha256,
            "content_sha256": content_sha256,
            "templates_count": len(template_entries),
            "templates_bytes": templates_bytes_total,
            "integrity_check": "ok",
            "counts": counts,
        }

        buf = BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("shopbridge.db", db_bytes_data)
            if settings_bytes_data is not None:
                zf.writestr("settings.json", settings_bytes_data)
            for arcname, tpl_bytes, _tpl_sha in template_entries:
                zf.writestr(arcname, tpl_bytes)
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))

        zip_bytes = buf.getvalue()
        manifest["zip_bytes"] = len(zip_bytes)
        return zip_bytes, manifest


def _sigv4_sign_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    return _hmac(k_service, "aws4_request")


def _r2_signed_request(
    method: str,
    *,
    settings: R2BackupSettings,
    object_key: str | None = None,
    query_params: dict[str, str] | None = None,
    content: bytes = b"",
    content_type: str | None = None,
    timeout: float = 30.0,
) -> httpx.Response:
    if not settings.is_configured:
        raise BackupError("Cloudflare R2 credentials are not configured.")

    parsed = urlparse(settings.endpoint)
    host = parsed.netloc
    base_path = parsed.path.rstrip("/")

    key_part = f"/{quote(object_key.lstrip('/'), safe='/-_.~')}" if object_key else ""
    canonical_uri = f"{base_path}/{quote(settings.bucket, safe='-_.~')}{key_part}"
    if not canonical_uri.startswith("/"):
        canonical_uri = "/" + canonical_uri

    sorted_params = sorted((str(k), str(v)) for k, v in (query_params or {}).items())
    canonical_querystring = "&".join(
        f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted_params
    )

    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(content).hexdigest() if content else _S3_EMPTY_SHA256

    headers_to_sign = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    signed_headers_keys = sorted(headers_to_sign.keys())
    canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in signed_headers_keys)
    signed_headers = ";".join(signed_headers_keys)

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_querystring,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    credential_scope = f"{date_stamp}/{settings.region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = _sigv4_sign_key(settings.secret_access_key, date_stamp, settings.region)
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    authorization = (
        f"AWS4-HMAC-SHA256 Credential={settings.access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    url = f"{parsed.scheme}://{host}{canonical_uri}"
    if canonical_querystring:
        url = f"{url}?{canonical_querystring}"

    request_headers = {
        "Authorization": authorization,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if content_type:
        request_headers["Content-Type"] = content_type

    with httpx.Client(timeout=timeout) as client:
        return client.request(
            method.upper(),
            url,
            headers=request_headers,
            content=content if method.upper() in {"PUT", "POST"} else None,
        )


def _latest_pointer_key(settings: R2BackupSettings) -> str:
    return f"{settings.prefix}/latest.json"


def r2_get_latest_pointer(settings: R2BackupSettings | None = None) -> dict[str, Any] | None:
    cfg = settings or get_r2_backup_settings()
    if not cfg.is_configured:
        return None
    resp = _r2_signed_request("GET", settings=cfg, object_key=_latest_pointer_key(cfg), timeout=15.0)
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        raise BackupError(f"R2 read failed ({resp.status_code}): {resp.text[:200]}")
    try:
        return json.loads(resp.text)
    except json.JSONDecodeError:
        return None


def r2_list_backups(settings: R2BackupSettings | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    cfg = settings or get_r2_backup_settings()
    if not cfg.is_configured:
        return []
    entries: list[dict[str, Any]] = []
    continuation_token: str | None = None
    while True:
        params = {"list-type": "2", "prefix": f"{cfg.prefix}/"}
        if continuation_token:
            params["continuation-token"] = continuation_token
        resp = _r2_signed_request("GET", settings=cfg, query_params=params, timeout=20.0)
        if resp.status_code >= 400:
            raise BackupError(f"R2 list failed ({resp.status_code}): {resp.text[:200]}")
        root = ET.fromstring(resp.text)
        ns_match = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
        for item in root.findall(f"{ns_match}Contents"):
            key_el = item.find(f"{ns_match}Key")
            mod_el = item.find(f"{ns_match}LastModified")
            size_el = item.find(f"{ns_match}Size")
            key = key_el.text if key_el is not None and key_el.text else ""
            if not key.endswith(".zip"):
                continue
            entries.append({
                "key": key,
                "last_modified": mod_el.text if mod_el is not None and mod_el.text else "",
                "size": int(size_el.text) if size_el is not None and size_el.text else 0,
            })
        truncated_el = root.find(f"{ns_match}IsTruncated")
        token_el = root.find(f"{ns_match}NextContinuationToken")
        is_truncated = truncated_el is not None and (truncated_el.text or "").lower() == "true"
        if not is_truncated or token_el is None or not token_el.text:
            break
        continuation_token = token_el.text

    entries.sort(key=lambda x: (x["last_modified"], x["key"]), reverse=True)
    return entries[:limit] if limit > 0 else entries


def _prune_old_r2_backups(settings: R2BackupSettings) -> int:
    if settings.retention_count <= 0:
        return 0
    all_entries = r2_list_backups(settings, limit=0)
    stale = all_entries[settings.retention_count:]
    deleted = 0
    for entry in stale:
        resp = _r2_signed_request("DELETE", settings=settings, object_key=entry["key"], timeout=15.0)
        if resp.status_code < 400 or resp.status_code == 404:
            deleted += 1
    return deleted


def r2_download_backup(object_key: str, settings: R2BackupSettings | None = None) -> bytes:
    cfg = settings or get_r2_backup_settings()
    resp = _r2_signed_request("GET", settings=cfg, object_key=object_key, timeout=60.0)
    if resp.status_code >= 400:
        raise BackupError(f"R2 download failed ({resp.status_code}): {resp.text[:200]}")
    return resp.content


def restore_backup_zip_bytes(
    zip_bytes: bytes,
    *,
    target_db_path: Path | None = None,
    restore_settings: bool = True,
    restore_templates: bool = True,
    templates_dir: Path | None = None,
) -> dict[str, Any]:
    """Verify and restore a backed-up SQLite snapshot ZIP cleanly onto disk."""
    dest_db = Path(target_db_path) if target_db_path is not None else DB_PATH
    dest_tpl_dir = Path(templates_dir) if templates_dir is not None else BARTENDER_TEMPLATES_DIR
    with tempfile.TemporaryDirectory(prefix="sb_restore_") as tmp_dir_raw:
        tmp_dir = Path(tmp_dir_raw)
        template_files: list[tuple[str, bytes]] = []
        with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            if "shopbridge.db" not in names:
                raise BackupError("Backup archive does not contain shopbridge.db.")
            extracted_db = tmp_dir / "shopbridge.db"
            extracted_db.write_bytes(zf.read("shopbridge.db"))

            manifest = {}
            if "manifest.json" in names:
                try:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                except Exception:
                    manifest = {}

            settings_bytes = zf.read("settings.json") if restore_settings and "settings.json" in names else None
            if restore_templates:
                for arcname in sorted(names):
                    if not arcname.startswith("bartender_templates/") or not arcname.lower().endswith(".btw"):
                        continue
                    rel = arcname[len("bartender_templates/"):]
                    if not rel or "/" in rel or "\\" in rel or rel in {".", ".."} or Path(rel).name != rel:
                        continue
                    template_files.append((rel, zf.read(arcname)))

        check_conn = sqlite3.connect(str(extracted_db), timeout=15.0)
        try:
            row = check_conn.execute("PRAGMA integrity_check").fetchone()
            if not row or str(row[0]).lower() != "ok":
                raise BackupError(f"Archive database failed integrity check: {row[0] if row else 'unknown'}")
        finally:
            check_conn.close()

        expected_sha = manifest.get("db_sha256")
        actual_sha = hashlib.sha256(extracted_db.read_bytes()).hexdigest()
        if expected_sha and expected_sha != actual_sha:
            raise BackupError("Archive checksum mismatch.")

        dest_db.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{dest_db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

        staged_dest = dest_db.with_suffix(".db.restoring")
        shutil.copy2(extracted_db, staged_dest)
        os.replace(staged_dest, dest_db)

        if settings_bytes is not None:
            settings_dest = DATA_DIR / "settings.json"
            settings_dest.parent.mkdir(parents=True, exist_ok=True)
            settings_dest.write_bytes(settings_bytes)

        if template_files:
            dest_tpl_dir.mkdir(parents=True, exist_ok=True)
            for tpl_name, tpl_bytes in template_files:
                (dest_tpl_dir / tpl_name).write_bytes(tpl_bytes)

        return {
            "ok": True,
            "restored_db": str(dest_db),
            "db_sha256": actual_sha,
            "restored_templates": len(template_files),
            "manifest": manifest,
        }


class R2BackupManager:
    """Thread-safe background Cloudflare R2 backup coordinator."""

    def __init__(self) -> None:
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._dirty = False
        self._dirty_since: float | None = None
        self._last_uploaded_sha: str | None = None
        self._last_status: str = "idle"
        self._last_uploaded_at: str | None = None
        self._last_key: str | None = None
        self._last_zip_bytes: int | None = None
        self._last_error: str | None = None
        self._last_counts: dict[str, int] = {}

    def status_snapshot(self) -> dict[str, Any]:
        cfg = get_r2_backup_settings()
        with self._state_lock:
            return {
                "enabled": cfg.enabled,
                "configured": cfg.is_configured,
                "bucket": cfg.bucket,
                "prefix": cfg.prefix,
                "endpoint": cfg.endpoint,
                "interval_minutes": cfg.interval_minutes,
                "debounce_seconds": cfg.debounce_seconds,
                "retention_count": cfg.retention_count,
                "running": bool(self._thread and self._thread.is_alive()),
                "dirty": self._dirty,
                "last_status": self._last_status,
                "last_uploaded_at": self._last_uploaded_at,
                "last_key": self._last_key,
                "last_zip_bytes": self._last_zip_bytes,
                "last_error": self._last_error,
                "last_counts": dict(self._last_counts),
            }

    def notify_dirty(self) -> None:
        cfg = get_r2_backup_settings()
        if not (cfg.enabled and cfg.is_configured):
            return
        with self._state_lock:
            self._dirty = True
            if self._dirty_since is None:
                self._dirty_since = time.monotonic()
        self._wake_event.set()

    def run_backup_now(
        self,
        *,
        force: bool = False,
        settings: R2BackupSettings | None = None,
        db_path: Path | None = None,
        templates_dir: Path | None = None,
    ) -> dict[str, Any]:
        cfg = settings or get_r2_backup_settings()
        if not cfg.is_configured:
            with self._state_lock:
                self._last_status = "unconfigured"
                self._last_error = "Cloudflare R2 credentials are missing."
            return {"ok": False, "status": "unconfigured", "message": "Cloudflare R2 credentials are missing."}

        with self._op_lock:
            zip_bytes, manifest = create_verified_backup_zip(db_path=db_path, templates_dir=templates_dir)
            db_sha256 = manifest["db_sha256"]
            content_sha256 = manifest.get("content_sha256") or db_sha256

            known_sha = self._last_uploaded_sha
            if not force and known_sha is None:
                try:
                    latest_ptr = r2_get_latest_pointer(cfg)
                    if latest_ptr:
                        known_ptr_sha = latest_ptr.get("content_sha256") or latest_ptr.get("db_sha256")
                        if known_ptr_sha:
                            known_sha = str(known_ptr_sha)
                        with self._state_lock:
                            self._last_uploaded_sha = known_sha
                            self._last_key = self._last_key or latest_ptr.get("key")
                            self._last_uploaded_at = self._last_uploaded_at or latest_ptr.get("uploaded_at")
                except Exception as exc:
                    logger.warning("Could not read latest R2 backup pointer: %s", exc)

            if not force and known_sha == content_sha256:
                with self._state_lock:
                    self._dirty = False
                    self._dirty_since = None
                    self._last_status = "unchanged"
                    self._last_error = None
                    self._last_counts = manifest.get("counts", {})
                return {
                    "ok": True,
                    "status": "unchanged",
                    "message": "Database and templates unchanged since last R2 backup.",
                    "db_sha256": db_sha256,
                    "content_sha256": content_sha256,
                    "key": self._last_key,
                }

            now_utc = datetime.now(timezone.utc)
            date_folder = now_utc.strftime("%Y-%m-%d")
            stamp = now_utc.strftime("%Y%m%d_%H%M%S")
            object_key = f"{cfg.prefix}/{date_folder}/shopbridge_{stamp}_{content_sha256[:8]}.zip"

            put_resp = _r2_signed_request(
                "PUT",
                settings=cfg,
                object_key=object_key,
                content=zip_bytes,
                content_type="application/zip",
                timeout=45.0,
            )
            if put_resp.status_code >= 400:
                msg = f"R2 upload failed ({put_resp.status_code}): {put_resp.text[:200]}"
                with self._state_lock:
                    self._last_status = "error"
                    self._last_error = msg
                raise BackupError(msg)

            pointer_payload = {
                "key": object_key,
                "uploaded_at": now_utc.isoformat(),
                "db_sha256": db_sha256,
                "content_sha256": content_sha256,
                "db_bytes": manifest["db_bytes"],
                "templates_count": manifest.get("templates_count", 0),
                "templates_bytes": manifest.get("templates_bytes", 0),
                "zip_bytes": manifest["zip_bytes"],
                "hostname": manifest["hostname"],
                "counts": manifest.get("counts", {}),
            }
            ptr_resp = _r2_signed_request(
                "PUT",
                settings=cfg,
                object_key=_latest_pointer_key(cfg),
                content=json.dumps(pointer_payload, indent=2).encode("utf-8"),
                content_type="application/json",
                timeout=15.0,
            )
            if ptr_resp.status_code >= 400:
                logger.warning("Failed to update latest R2 backup pointer: %s", ptr_resp.status_code)

            pruned = 0
            try:
                pruned = _prune_old_r2_backups(cfg)
            except Exception as exc:
                logger.warning("Could not prune old R2 backups: %s", exc)

            with self._state_lock:
                self._dirty = False
                self._dirty_since = None
                self._last_uploaded_sha = content_sha256
                self._last_status = "uploaded"
                self._last_uploaded_at = now_utc.isoformat()
                self._last_key = object_key
                self._last_zip_bytes = len(zip_bytes)
                self._last_error = None
                self._last_counts = manifest.get("counts", {})

            logger.info(
                "Uploaded verified R2 backup: key=%s size=%d bytes templates=%d pruned=%d",
                object_key,
                len(zip_bytes),
                manifest.get("templates_count", 0),
                pruned,
            )
            return {
                "ok": True,
                "status": "uploaded",
                "message": "Backup uploaded to Cloudflare R2.",
                "key": object_key,
                "zip_bytes": len(zip_bytes),
                "db_sha256": db_sha256,
                "content_sha256": content_sha256,
                "pruned": pruned,
                "manifest": manifest,
            }

    def _safe_run_backup(self, *, force: bool = False) -> None:
        try:
            self.run_backup_now(force=force)
        except Exception as exc:
            with self._state_lock:
                self._last_status = "error"
                self._last_error = str(exc)
            logger.warning("Cloudflare R2 backup attempt failed (will retry later): %s", exc)

    def _worker_loop(self) -> None:
        if not self._stop_event.wait(5.0):
            self._safe_run_backup(force=False)

        while not self._stop_event.is_set():
            cfg = get_r2_backup_settings()
            wait_seconds = float(cfg.interval_minutes * 60)
            with self._state_lock:
                if self._dirty and self._dirty_since is not None:
                    elapsed = max(0.0, time.monotonic() - self._dirty_since)
                    remaining = max(0.5, float(cfg.debounce_seconds) - elapsed)
                    wait_seconds = min(wait_seconds, remaining)

            self._wake_event.wait(timeout=wait_seconds)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break

            with self._state_lock:
                dirty = self._dirty
                dirty_since = self._dirty_since

            if dirty and dirty_since is not None:
                elapsed = time.monotonic() - dirty_since
                if elapsed < float(cfg.debounce_seconds):
                    continue
                self._safe_run_backup(force=False)
            elif not dirty:
                # Periodic heartbeat check (skips upload automatically if SHA unchanged)
                self._safe_run_backup(force=False)

    def start(self) -> None:
        if os.getenv("PYTEST_CURRENT_TEST"):
            return
        cfg = get_r2_backup_settings()
        if not (cfg.enabled and cfg.is_configured):
            return
        if resolve_sqlite_db_path() is None:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="ShopBridge-R2-Backup",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._thread and self._thread.is_alive():
            self._stop_event.set()
            self._wake_event.set()
            self._thread.join(timeout=3.0)
        with self._state_lock:
            is_dirty = self._dirty
        if is_dirty and not os.getenv("PYTEST_CURRENT_TEST"):
            cfg = get_r2_backup_settings()
            if cfg.enabled and cfg.is_configured and resolve_sqlite_db_path() is not None:
                self._safe_run_backup(force=False)


backup_manager = R2BackupManager()
