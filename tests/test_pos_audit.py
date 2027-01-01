import uuid
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from app.db import SessionLocal
from app.main import app, _is_pos_cart_mutation
from app.models import PosCart, PosCartItem, ProductFamily, LabelVariant, Sale, SaleItem, TallyItem
from app.services import sales_service
from app.services.sales_service import checkout_cart, save_sale_edit_cart, CheckoutError
from app.routes.pos import increase_pos_item, decrease_pos_item, pos_cart_version


@pytest.fixture
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def test_checkout_failure_restores_cart_status(db_session):
    # Setup active cart with an invalid item (rate missing)
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    family = ProductFamily(family_name="Test Item Lock", category="General")
    db_session.add(family)
    db_session.commit()

    unique_barcode = f"LCK_{uuid.uuid4().hex[:6].upper()}"
    variant = LabelVariant(
        family_id=family.id,
        barcode=unique_barcode,
        item_display_name="Test Item Lock",
        selling_price=None, # Missing price
        mrp=Decimal("100.00"),
    )
    db_session.add(variant)
    db_session.commit()

    cart_item = PosCartItem(
        cart_id=cart.id,
        variant_id=variant.id,
        qty=1,
        unit_price=None,
        rate_snapshot=None,
        mrp_snapshot=Decimal("100.00"),
        item_name_snapshot="Test Item Lock",
        source_type="barcode",
    )
    db_session.add(cart_item)
    db_session.commit()

    try:
        # Attempt checkout - should raise CheckoutError due to missing rate
        with pytest.raises(CheckoutError) as exc_info:
            checkout_cart(db_session, cart, payment_mode="cash")
        assert "Rate is missing" in str(exc_info.value)

        # Verify cart status was restored to 'active'
        db_session.refresh(cart)
        assert cart.status == "active", "Cart status must be restored to 'active' on checkout error"

        # Now fix the rate and verify checkout succeeds!
        cart_item.rate_snapshot = Decimal("80.00")
        cart_item.unit_price = Decimal("80.00")
        db_session.add(cart_item)
        db_session.commit()

        sale = checkout_cart(db_session, cart, payment_mode="cash")
        assert sale is not None
        assert sale.status == "completed"
        assert sale.total == Decimal("80.00")
        db_session.refresh(cart)
        assert cart.status == "checked_out"
    finally:
        # Cleanup test artifacts
        db_session.delete(variant)
        db_session.delete(family)
        db_session.commit()


def test_decrease_pos_item_deletes_when_qty_one(db_session):
    # Setup active cart with an item of qty 1
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    cart_item = PosCartItem(
        cart_id=cart.id,
        variant_id=None,
        qty=1,
        unit_price=Decimal("50.00"),
        rate_snapshot=Decimal("50.00"),
        mrp_snapshot=Decimal("50.00"),
        item_name_snapshot="Decrease Test Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Decrease Test Item",
    )
    db_session.add(cart_item)
    db_session.commit()
    db_session.refresh(cart_item)

    # Calling decrease on item with qty 1 should delete it
    decrease_pos_item(cart_item.id, db=db_session)

    # Verify item no longer exists
    deleted_item = db_session.get(PosCartItem, cart_item.id)
    assert deleted_item is None, "Item with qty 1 must be deleted on decrease"

    # Verify active cart has 0 items
    remaining_items = db_session.execute(
        select(PosCartItem).where(PosCartItem.cart_id == cart.id)
    ).scalars().all()
    assert len(remaining_items) == 0


def test_increase_pos_item_integer_arithmetic(db_session):
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()

    cart_item = PosCartItem(
        cart_id=cart.id,
        variant_id=None,
        qty=2,
        unit_price=Decimal("25.00"),
        rate_snapshot=Decimal("25.00"),
        item_name_snapshot="Increase Test Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Increase Test Item",
    )
    db_session.add(cart_item)
    db_session.commit()
    db_session.refresh(cart_item)

    # Increase quantity
    increase_pos_item(cart_item.id, db=db_session)
    db_session.refresh(cart_item)
    assert cart_item.qty == 3
    assert isinstance(cart_item.qty, int)


def test_pos_cart_version_signature(db_session):
    # Ensure active cart
    cart = db_session.scalar(select(PosCart).where(PosCart.status == "active"))
    if not cart:
        cart = PosCart(status="active", cart_mode="normal")
        db_session.add(cart)
        db_session.commit()

    v1 = pos_cart_version(db=db_session)
    assert "version" in v1
    assert "count" in v1

    # Adding an item changes version
    item = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("10.00"),
        rate_snapshot=Decimal("10.00"),
        item_name_snapshot="Version Test Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Version Test Item",
    )
    db_session.add(item)
    db_session.commit()

    v2 = pos_cart_version(db=db_session)
    assert v2["version"] != v1["version"], "Version must change when an item is added"

    # Cleaning up item
    db_session.delete(item)
    db_session.commit()


def test_checkout_lock_committed_and_retry_and_rollback(db_session, monkeypatch):
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    item = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("40.00"),
        rate_snapshot=Decimal("40.00"),
        item_name_snapshot="Retry Test Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Retry Test Item",
    )
    db_session.add(item)
    db_session.commit()

    existing_bill = f"SB-TEST-{uuid.uuid4().hex[:8].upper()}"
    collision_sale = Sale(
        bill_number=existing_bill,
        status="completed",
        subtotal=Decimal("10.00"),
        total=Decimal("10.00"),
        payment_mode="cash",
    )
    db_session.add(collision_sale)
    db_session.commit()

    unique_bill = f"SB-TEST-{uuid.uuid4().hex[:8].upper()}"
    attempts = {"count": 0}
    observed_other_session_status = {}

    def fake_next_bill_number(db, year=None):
        attempts["count"] += 1
        if attempts["count"] == 1:
            # Verify another DB session already sees 'checking_out'
            with SessionLocal() as other_db:
                other_cart = other_db.get(PosCart, cart.id)
                observed_other_session_status["first"] = other_cart.status if other_cart else None
            return existing_bill
        with SessionLocal() as other_db:
            other_cart = other_db.get(PosCart, cart.id)
            observed_other_session_status["retry"] = other_cart.status if other_cart else None
        return unique_bill

    monkeypatch.setattr(sales_service, "next_bill_number", fake_next_bill_number)
    created_sale = None
    try:
        created_sale = checkout_cart(db_session, cart, payment_mode="cash")
        assert created_sale.bill_number == unique_bill
        assert attempts["count"] == 2
        assert observed_other_session_status["first"] == "checking_out"
        assert observed_other_session_status["retry"] == "checking_out"
        db_session.refresh(cart)
        assert cart.status == "checked_out"
    finally:
        if created_sale:
            db_session.delete(created_sale)
        db_session.delete(collision_sale)
        db_session.delete(cart)
        db_session.commit()


def test_save_sale_edit_cart_rollback_restores_cart_status(db_session):
    sale = Sale(
        bill_number=f"SB-EDIT-{uuid.uuid4().hex[:8].upper()}",
        status="completed",
        subtotal=Decimal("25.00"),
        total=Decimal("25.00"),
        payment_mode="cash",
    )
    sale.items = [
        SaleItem(
            barcode="",
            item_name="Edit Rollback Item",
            tally_stock_item_name="Edit Rollback Item",
            qty=1,
            rate=Decimal("25.00"),
            amount=Decimal("25.00"),
        )
    ]
    db_session.add(sale)
    db_session.commit()
    db_session.refresh(sale)

    cart = PosCart(status="active", cart_mode="sale_edit", source_sale_id=sale.id)
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    bad_item = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("50.00"),
        rate_snapshot=Decimal("50.00"),
        mrp_snapshot=Decimal("40.00"),  # Invalid: MRP < Rate triggers CheckoutError
        item_name_snapshot="Edit Rollback Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Edit Rollback Item",
    )
    db_session.add(bad_item)
    db_session.commit()

    try:
        with pytest.raises(CheckoutError) as exc_info:
            save_sale_edit_cart(db_session, cart, payment_mode="cash")
        assert "MRP cannot be lower than Rate" in str(exc_info.value)
        db_session.refresh(cart)
        assert cart.status == "active"

        # Session must still be usable (no PendingRollbackError)
        assert db_session.get(Sale, sale.id) is not None
    finally:
        db_session.delete(cart)
        db_session.delete(sale)
        db_session.commit()


def test_pos_cart_mutation_lock_coverage():
    assert _is_pos_cart_mutation("/pos", "GET") is True
    assert _is_pos_cart_mutation("/pos/cart", "GET") is True
    assert _is_pos_cart_mutation("/pos/cart/held", "GET") is True
    assert _is_pos_cart_mutation("/pos/cart/version", "GET") is False
    assert _is_pos_cart_mutation("/pos/scan", "POST") is True
    assert _is_pos_cart_mutation("/pos/cart/items/1/update", "POST") is True
    assert _is_pos_cart_mutation("/pos/checkout/json", "POST") is True
    assert _is_pos_cart_mutation("/sales/12/delete", "POST") is True
    assert _is_pos_cart_mutation("/sales/bulk-delete", "POST") is True
    assert _is_pos_cart_mutation("/variants/12/delete", "POST") is True
    assert _is_pos_cart_mutation("/variants/bulk-delete", "POST") is True


def test_async_pos_routes_threadpool_roundtrip(db_session):
    family = ProductFamily(family_name="Threadpool Test Family", category="General")
    db_session.add(family)
    db_session.commit()

    barcode = f"TP_{uuid.uuid4().hex[:6].upper()}"
    variant = LabelVariant(
        family_id=family.id,
        barcode=barcode,
        item_display_name="Threadpool Variant",
        selling_price=Decimal("30.00"),
        mrp=Decimal("40.00"),
        status="active",
    )
    db_session.add(variant)
    db_session.commit()

    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    client = TestClient(app)
    sale_id = None
    try:
        r_scan = client.post("/pos/scan", json={"barcode": barcode})
        assert r_scan.status_code == 200
        item_id = r_scan.json()["item"]["id"]

        r_lookup = client.post("/pos/lookup-barcodes", json={"candidates": [barcode]})
        assert r_lookup.status_code == 200
        assert len(r_lookup.json()["matches"]) == 1

        r_upd = client.post(f"/pos/cart/items/{item_id}/update", json={"qty": 2})
        assert r_upd.status_code == 200
        assert r_upd.json()["total"] == "60.00"

        r_chk = client.post("/pos/checkout/json", json={"payment_mode": "cash"})
        assert r_chk.status_code == 200
        chk_data = r_chk.json()
        sale_id = chk_data["sale_id"]
        assert chk_data["cart"]["version"] == "empty"
        assert chk_data["cart"]["items"] == []
        assert any(s["id"] == sale_id for s in chk_data["recent_sales"])
    finally:
        if sale_id:
            sale = db_session.get(Sale, sale_id)
            if sale:
                db_session.delete(sale)
        cart_obj = db_session.get(PosCart, cart.id)
        if cart_obj:
            db_session.delete(cart_obj)
        db_session.delete(variant)
        db_session.delete(family)
        db_session.commit()


def test_cart_payload_version_matches_version_endpoint(db_session):
    family = ProductFamily(family_name="Version Sync Family", category="General")
    db_session.add(family)
    db_session.commit()

    barcode = f"VS_{uuid.uuid4().hex[:6].upper()}"
    variant = LabelVariant(
        family_id=family.id,
        barcode=barcode,
        item_display_name="Version Sync Variant",
        selling_price=Decimal("45.00"),
        mrp=Decimal("50.00"),
        status="active",
    )
    db_session.add(variant)
    db_session.commit()

    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    client = TestClient(app)
    try:
        r_scan = client.post("/pos/scan", json={"barcode": barcode})
        assert r_scan.status_code == 200
        scan_cart = r_scan.json()["cart"]
        r_ver = client.get("/pos/cart/version")
        assert r_ver.status_code == 200
        assert scan_cart["version"] == r_ver.json()["version"]

        item_id = r_scan.json()["item"]["id"]
        r_upd = client.post(f"/pos/cart/items/{item_id}/update", json={"qty": 3})
        assert r_upd.status_code == 200
        r_ver2 = client.get("/pos/cart/version")
        assert r_upd.json()["version"] == r_ver2.json()["version"]
        assert r_upd.json()["version"] != scan_cart["version"]
    finally:
        cart_obj = db_session.get(PosCart, cart.id)
        if cart_obj:
            db_session.delete(cart_obj)
        db_session.delete(variant)
        db_session.delete(family)
        db_session.commit()


def test_discard_purges_cart_and_items(db_session):
    cart = PosCart(status="held", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    item = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("15.00"),
        rate_snapshot=Decimal("15.00"),
        item_name_snapshot="Purge Test Item",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Purge Test Item",
    )
    db_session.add(item)
    db_session.commit()
    item_id = item.id
    cart_id = cart.id

    client = TestClient(app)
    resp = client.post(f"/pos/cart/held/{cart_id}/discard")
    assert resp.status_code == 200
    db_session.expire_all()
    assert db_session.get(PosCart, cart_id) is None
    assert db_session.get(PosCartItem, item_id) is None


def test_catalog_version_changes_on_new_variant(db_session):
    client = TestClient(app)
    v_before = client.get("/pos/cart/version")
    assert v_before.status_code == 200
    cat_ver_1 = v_before.json()["catalog_version"]
    assert cat_ver_1

    cat_resp_1 = client.get("/pos/search/catalog")
    assert cat_resp_1.status_code == 200
    assert cat_resp_1.json()["catalog_version"] == cat_ver_1

    family = ProductFamily(family_name="Catalog Sync Family", category="General")
    db_session.add(family)
    db_session.commit()
    variant = LabelVariant(
        family_id=family.id,
        barcode=f"CAT_{uuid.uuid4().hex[:6].upper()}",
        item_display_name="Catalog Sync Variant",
        selling_price=Decimal("30.00"),
        mrp=Decimal("35.00"),
        status="active",
    )
    db_session.add(variant)
    db_session.commit()
    try:
        v_after = client.get("/pos/cart/version")
        assert v_after.status_code == 200
        cat_ver_2 = v_after.json()["catalog_version"]
        assert cat_ver_2 != cat_ver_1

        cat_resp_2 = client.get("/pos/search/catalog")
        assert cat_resp_2.status_code == 200
        assert cat_resp_2.json()["catalog_version"] == cat_ver_2
        assert any(i.get("barcode") == variant.barcode for i in cat_resp_2.json()["items"])
    finally:
        db_session.delete(variant)
        db_session.delete(family)
        db_session.commit()


def test_held_carts_batched_summary_matches_items(db_session):
    cart = PosCart(status="held", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    i1 = PosCartItem(
        cart_id=cart.id,
        qty=2,
        unit_price=Decimal("50.00"),
        rate_snapshot=Decimal("50.00"),
        item_name_snapshot="Held Sum A",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Held Sum A",
    )
    i2 = PosCartItem(
        cart_id=cart.id,
        qty=-1,
        unit_price=Decimal("20.00"),
        rate_snapshot=Decimal("20.00"),
        item_name_snapshot="Held Sum B",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Held Sum B",
    )
    db_session.add_all([i1, i2])
    db_session.commit()

    client = TestClient(app)
    try:
        r = client.get("/pos/cart/held")
        assert r.status_code == 200
        entry = next((x for x in r.json()["items"] if x["id"] == cart.id), None)
        assert entry is not None
        assert entry["lines"] == 2
        assert entry["count"] == 2
        assert entry["total"] == "80.00"
    finally:
        c = db_session.get(PosCart, cart.id)
        if c:
            db_session.delete(c)
            db_session.commit()


def test_replace_rejects_inactive_tally_item(db_session):
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    active_item = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("10.00"),
        rate_snapshot=Decimal("10.00"),
        item_name_snapshot="Starting Line",
        source_type="tally_item",
        tally_stock_item_name_snapshot="Starting Line",
    )
    inactive_tally = TallyItem(
        name=f"Inactive_{uuid.uuid4().hex[:6]}",
        normalized_name=f"inactive_{uuid.uuid4().hex[:6]}",
        active_status="inactive",
    )
    db_session.add_all([active_item, inactive_tally])
    db_session.commit()

    client = TestClient(app)
    try:
        resp = client.post(
            f"/pos/cart/items/{active_item.id}/replace",
            json={"result_type": "tally_item", "id": inactive_tally.id},
        )
        assert resp.status_code == 404
    finally:
        db_session.delete(inactive_tally)
        c = db_session.get(PosCart, cart.id)
        if c:
            db_session.delete(c)
        db_session.commit()


def test_cart_version_updates_on_mrp_only_edit(db_session):
    cart = PosCart(status="active", cart_mode="normal")
    db_session.add(cart)
    db_session.commit()
    db_session.refresh(cart)

    line = PosCartItem(
        cart_id=cart.id,
        qty=1,
        unit_price=Decimal("80.00"),
        rate_snapshot=Decimal("80.00"),
        mrp_snapshot=Decimal("100.00"),
        item_name_snapshot="MRP Version Test",
        source_type="tally_item",
        tally_stock_item_name_snapshot="MRP Version Test",
    )
    db_session.add(line)
    db_session.commit()

    client = TestClient(app)
    try:
        v1 = client.get("/pos/cart/version").json()["version"]
        r_upd = client.post(f"/pos/cart/items/{line.id}/update", json={"mrp": "120.00"})
        assert r_upd.status_code == 200
        v2 = client.get("/pos/cart/version").json()["version"]
        assert v2 != v1
        assert r_upd.json()["version"] == v2
    finally:
        c = db_session.get(PosCart, cart.id)
        if c:
            db_session.delete(c)
            db_session.commit()


def test_pos_html_contains_fast_scan_and_valid_js():
    client = TestClient(app)
    resp = client.get("/pos")
    assert resp.status_code == 200
    html = resp.text
    for marker in (
        "exactBarcodeMap",
        "refreshSearchCatalog",
        "looksLikeBarcodeToken",
        "scheduleCartPoll",
        "updateBillNavSelectionDom",
        "tallyConfirmModal",
        "askTallyConfirm",
        "applyOptimisticTallyAdd",
        "applyOptimisticBarcodeHit",
    ):
        assert marker in html
    assert html.count("window.confirm(") <= 1  # fallback inside askTallyConfirm only
