import asyncio
from contextlib import asynccontextmanager
import logging
import os
from datetime import datetime, timezone, timedelta

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, text

from app.config import DATA_DIR, STATIC_DIR
from app.db import init_db, SessionLocal
from app.models import Sale
from app.routes import families, pos, print_jobs, sales, scan, tally, templates as template_routes, variants, voice as voice_routes, workflow, receiving
from app.services.backup_service import backup_manager, resolve_sqlite_db_path
from app.services.instance_lock import InterProcessLock


def recover_interrupted_extraction_jobs(db) -> int:
    """Mark any ExtractionJob still in PENDING/PROCESSING across restarts as FAILED."""
    from sqlalchemy import select
    from app.models import ExtractionJob

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_jobs = db.scalars(
        select(ExtractionJob).where(ExtractionJob.status.in_(["PENDING", "PROCESSING"]))
    ).all()
    if not stale_jobs:
        return 0
    for j in stale_jobs:
        j.status = "FAILED"
        j.error = "Extraction interrupted by server restart. Please retry."
        j.completed_at = now_utc
    db.commit()
    return len(stale_jobs)


@asynccontextmanager
async def lifespan(app: FastAPI):
    server_lock: InterProcessLock | None = None
    if not os.getenv("PYTEST_CURRENT_TEST") and resolve_sqlite_db_path() is not None:
        server_lock = InterProcessLock(DATA_DIR / "shopbridge.server.lock")
        if not server_lock.acquire(timeout_seconds=1.5, poll_interval=0.1):
            raise RuntimeError(
                "Another ShopBridge server instance is already running for this data directory."
            )

    try:
        init_db()

        # Auto-delete bills older than 20 days
        db = SessionLocal()
        try:
            cutoff_date = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=20)
            # We must use ORM delete to trigger 'delete-orphan' cascade on SaleItem
            from sqlalchemy import select, update
            from app.models import PosCart, PosCartItem
            old_sales = db.scalars(select(Sale).where(Sale.created_at < cutoff_date)).all()
            count = len(old_sales)
            if count > 0:
                sale_ids = [s.id for s in old_sales]
                db.execute(update(PosCart).where(PosCart.source_sale_id.in_(sale_ids)).values(source_sale_id=None))
                for sale in old_sales:
                    db.delete(sale)
                db.commit()
                logging.info(f"Auto-deleted {count} old bills on startup.")

            # Purge discarded and checked-out POS carts and their orphaned items
            stale_cart_ids = db.scalars(
                select(PosCart.id).where(PosCart.status.in_(["discarded", "checked_out"]))
            ).all()
            if stale_cart_ids:
                db.execute(PosCartItem.__table__.delete().where(PosCartItem.cart_id.in_(stale_cart_ids)))
                db.execute(PosCart.__table__.delete().where(PosCart.id.in_(stale_cart_ids)))
                db.commit()
                logging.info(f"Purged {len(stale_cart_ids)} discarded/checked-out POS carts on startup.")

            recovered = recover_interrupted_extraction_jobs(db)
            if recovered:
                logging.warning(f"Marked {recovered} interrupted AI extraction job(s) as FAILED on startup.")
        except Exception as e:
            logging.error(f"Failed to auto-delete old bills on startup: {e}")
            db.rollback()
        finally:
            db.close()

        backup_manager.start()
        try:
            yield
        finally:
            backup_manager.stop()
            if resolve_sqlite_db_path() is not None:
                try:
                    with SessionLocal() as ckpt_db:
                        ckpt_db.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                except Exception:
                    pass
    finally:
        if server_lock is not None:
            server_lock.release()


app = FastAPI(title="ShopBridge", version="0.1.0", lifespan=lifespan)
app.state.pos_cart_mutation_lock = asyncio.Lock()
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class _SuppressPosCartAccessLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return "/pos/cart" not in message


logging.getLogger("uvicorn.access").addFilter(_SuppressPosCartAccessLogs())


def _is_pos_cart_mutation(path: str, method: str) -> bool:
    upper_method = method.upper()
    if upper_method == "GET" and path in {"/pos", "/pos/cart", "/pos/cart/held"}:
        return True
    if upper_method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    if (
        path == "/pos/scan"
        or path.startswith("/pos/cart")
        or path.startswith("/pos/checkout")
    ):
        return True
    if path == "/sales/bulk-delete" or (path.startswith("/sales/") and path.endswith("/delete")):
        return True
    if path == "/variants/bulk-delete" or (path.startswith("/variants/") and path.endswith("/delete")):
        return True
    return False


def _should_trigger_r2_backup(path: str, method: str, status_code: int) -> bool:
    if status_code >= 400 or method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    if path.startswith("/settings/backup"):
        return False
    return (
        path.startswith("/pos/checkout")
        or path.startswith("/sales")
        or path.startswith("/variants")
        or path.startswith("/families")
        or path.startswith("/receiving")
        or path.startswith("/templates")
        or path.startswith("/tally")
        or path.startswith("/settings")
    )


@app.middleware("http")
async def serialize_pos_cart_mutations(request, call_next):
    if _is_pos_cart_mutation(request.url.path, request.method):
        async with request.app.state.pos_cart_mutation_lock:
            response = await call_next(request)
    else:
        response = await call_next(request)
    if _should_trigger_r2_backup(request.url.path, request.method, response.status_code):
        backup_manager.notify_dirty()
    return response


@app.get("/health")
def health():
    return {"ok": True, "pid": os.getpid()}


@app.get("/")
def home():
    return RedirectResponse("/new-stock", status_code=303)


app.include_router(workflow.router)
app.include_router(voice_routes.router)
app.include_router(pos.router)
app.include_router(sales.router)
app.include_router(scan.router)
app.include_router(families.router)
app.include_router(variants.router)
app.include_router(template_routes.router)
app.include_router(print_jobs.router)
app.include_router(tally.router)
app.include_router(receiving.router)
