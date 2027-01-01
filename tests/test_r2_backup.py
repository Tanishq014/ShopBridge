from __future__ import annotations

import sqlite3
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app, _should_trigger_r2_backup
from app.services import backup_service
from app.services.backup_service import (
    R2BackupManager,
    R2BackupSettings,
    create_verified_backup_zip,
    restore_backup_zip_bytes,
)


def _dummy_settings(**overrides) -> R2BackupSettings:
    data = dict(
        enabled=True,
        endpoint="https://example-account.r2.cloudflarestorage.com",
        bucket="shopbridge-test",
        region="auto",
        prefix="shopbridge-backups",
        access_key_id="TESTACCESSKEY",
        secret_access_key="TESTSECRETKEY",
        interval_minutes=15,
        debounce_seconds=30,
        retention_count=2,
    )
    data.update(overrides)
    return R2BackupSettings(**data)


def test_hot_backup_captures_uncheckpointed_wal_and_restores(tmp_path: Path):
    db_file = tmp_path / "shopbridge.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, bill_number TEXT)")
    conn.execute("INSERT INTO sales (bill_number) VALUES ('BILL-001')")
    conn.commit()

    # Keep a second connection writing an uncommitted-to-main-db WAL frame
    conn.execute("INSERT INTO sales (bill_number) VALUES ('BILL-002-WAL')")
    conn.commit()

    tpl_dir = tmp_path / "bartender_templates"
    tpl_dir.mkdir()
    (tpl_dir / "small_1.btw").write_bytes(b"BTW-SMALL-1")
    (tpl_dir / "ignore.txt").write_text("not btw", encoding="utf-8")

    zip_bytes, manifest = create_verified_backup_zip(db_path=db_file, include_settings=False, templates_dir=tpl_dir)
    conn.close()

    assert manifest["integrity_check"] == "ok"
    assert manifest["counts"]["sales"] == 2
    assert manifest["templates_count"] == 1

    with zipfile.ZipFile(BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert {"shopbridge.db", "manifest.json", "bartender_templates/small_1.btw"} <= names
        assert "bartender_templates/ignore.txt" not in names

    restore_target = tmp_path / "restored" / "shopbridge.db"
    restored_tpl_dir = tmp_path / "restored" / "bartender_templates"
    res = restore_backup_zip_bytes(
        zip_bytes,
        target_db_path=restore_target,
        restore_settings=False,
        templates_dir=restored_tpl_dir,
    )
    assert res["ok"] is True
    assert res["restored_templates"] == 1
    assert (restored_tpl_dir / "small_1.btw").read_bytes() == b"BTW-SMALL-1"

    restored_conn = sqlite3.connect(str(restore_target))
    try:
        rows = [r[0] for r in restored_conn.execute("SELECT bill_number FROM sales ORDER BY id").fetchall()]
        assert rows == ["BILL-001", "BILL-002-WAL"]
    finally:
        restored_conn.close()


def test_r2_manager_dedup_and_retention_pruning(tmp_path: Path):
    db_file = tmp_path / "shopbridge.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, note TEXT)")
    conn.execute("INSERT INTO sales (note) VALUES ('one')")
    conn.commit()
    conn.close()

    store: dict[str, bytes] = {}
    calls: list[tuple[str, str | None]] = []

    def fake_request(method, *, settings, object_key=None, query_params=None, content=b"", content_type=None, timeout=30.0):
        calls.append((method, object_key))

        class Resp:
            def __init__(self, status_code: int, body: bytes = b""):
                self.status_code = status_code
                self.content = body
                self.text = body.decode("utf-8", errors="ignore")

        if method == "PUT" and object_key:
            store[object_key] = content
            return Resp(200)
        if method == "GET" and object_key:
            if object_key in store:
                return Resp(200, store[object_key])
            return Resp(404)
        if method == "GET" and query_params and query_params.get("list-type") == "2":
            items_xml = "".join(
                f"<Contents><Key>{k}</Key><LastModified>2027-01-01T00:00:0{i}Z</LastModified><Size>{len(v)}</Size></Contents>"
                for i, (k, v) in enumerate(sorted(store.items()))
                if k.endswith(".zip")
            )
            xml = f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult><IsTruncated>false</IsTruncated>{items_xml}</ListBucketResult>'
            return Resp(200, xml.encode("utf-8"))
        if method == "DELETE" and object_key:
            store.pop(object_key, None)
            return Resp(204)
        return Resp(400)

    tpl_dir = tmp_path / "bartender_templates"
    tpl_dir.mkdir()
    (tpl_dir / "small_1.btw").write_bytes(b"V1")

    cfg = _dummy_settings(retention_count=1)
    mgr = R2BackupManager()
    with patch.object(backup_service, "_r2_signed_request", side_effect=fake_request):
        r1 = mgr.run_backup_now(force=False, settings=cfg, db_path=db_file, templates_dir=tpl_dir)
        assert r1["status"] == "uploaded"

        r2 = mgr.run_backup_now(force=False, settings=cfg, db_path=db_file, templates_dir=tpl_dir)
        assert r2["status"] == "unchanged"

        # Editing only a BarTender template must trigger a fresh upload even when DB is unchanged
        (tpl_dir / "small_1.btw").write_bytes(b"V2-EDITED")
        r_tpl = mgr.run_backup_now(force=False, settings=cfg, db_path=db_file, templates_dir=tpl_dir)
        assert r_tpl["status"] == "uploaded"
        assert r_tpl["pruned"] == 1

        # Modify DB -> force=False should upload new version and prune old zip to keep retention_count=1
        conn2 = sqlite3.connect(str(db_file))
        conn2.execute("INSERT INTO sales (note) VALUES ('two')")
        conn2.commit()
        conn2.close()

        r3 = mgr.run_backup_now(force=False, settings=cfg, db_path=db_file, templates_dir=tpl_dir)
        assert r3["status"] == "uploaded"
        assert r3["pruned"] == 1
        zip_keys = [k for k in store if k.endswith(".zip")]
        assert len(zip_keys) == 1
        assert "shopbridge-backups/latest.json" in store


def test_backup_settings_routes_and_trigger_filter():
    assert _should_trigger_r2_backup("/pos/checkout/json", "POST", 200) is True
    assert _should_trigger_r2_backup("/templates/1/edit", "POST", 200) is True
    assert _should_trigger_r2_backup("/pos/scan", "POST", 200) is False
    assert _should_trigger_r2_backup("/pos/cart/version", "GET", 200) is False
    assert _should_trigger_r2_backup("/settings/backup/now", "POST", 303) is False

    client = TestClient(app)
    r_settings = client.get("/settings")
    assert r_settings.status_code == 200
    assert "Cloudflare R2 Online Database Backup" in r_settings.text

    r_status = client.get("/settings/backup/status")
    assert r_status.status_code == 200
    assert "configured" in r_status.json()

    r_dl = client.get("/settings/backup/download")
    assert r_dl.status_code == 200
    assert r_dl.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(BytesIO(r_dl.content), "r") as zf:
        assert "shopbridge.db" in zf.namelist()
        assert "manifest.json" in zf.namelist()
