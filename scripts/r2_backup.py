"""CLI helper to create, list, or restore Cloudflare R2 ShopBridge backups."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import DB_PATH  # noqa: E402
from app.services.backup_service import (  # noqa: E402
    backup_manager,
    get_r2_backup_settings,
    r2_download_backup,
    r2_get_latest_pointer,
    r2_list_backups,
    restore_backup_zip_bytes,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="ShopBridge Cloudflare R2 database backup tool")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("backup", help="Force an immediate verified hot backup upload to Cloudflare R2")

    list_cmd = sub.add_parser("list", help="List available ShopBridge backup snapshots in Cloudflare R2")
    list_cmd.add_argument("--limit", type=int, default=20)

    restore_cmd = sub.add_parser("restore-latest", help="Download and verify the latest R2 backup snapshot")
    restore_cmd.add_argument("--target", type=Path, default=DB_PATH, help="Destination SQLite file path")
    restore_cmd.add_argument("--no-settings", action="store_true", help="Do not overwrite settings.json")

    args = parser.parse_args()
    settings = get_r2_backup_settings()
    if not settings.is_configured:
        print("Error: Cloudflare R2 credentials are not set in .env.", file=sys.stderr)
        return 1

    if args.command == "backup":
        res = backup_manager.run_backup_now(force=True, settings=settings)
        print(res)
        return 0 if res.get("ok") else 1

    if args.command == "list":
        entries = r2_list_backups(settings=settings, limit=args.limit)
        if not entries:
            print("No R2 backup snapshots found.")
            return 0
        for entry in entries:
            kb = entry["size"] / 1024.0
            print(f"{entry['key']}  ({kb:.1f} KB)  {entry['last_modified']}")
        return 0

    if args.command == "restore-latest":
        pointer = r2_get_latest_pointer(settings=settings)
        key = pointer.get("key") if pointer else None
        if not key:
            entries = r2_list_backups(settings=settings, limit=1)
            key = entries[0]["key"] if entries else None
        if not key:
            print("Error: No backups available in Cloudflare R2.", file=sys.stderr)
            return 1
        print(f"Downloading {key}...")
        zip_bytes = r2_download_backup(key, settings=settings)
        res = restore_backup_zip_bytes(
            zip_bytes,
            target_db_path=args.target,
            restore_settings=not args.no_settings,
        )
        print(res)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
