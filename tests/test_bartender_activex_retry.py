from contextlib import contextmanager
from types import SimpleNamespace
import pytest

from app.services import bartender_activex_service as bts


def test_print_retries_after_stale_com_open_failure(tmp_path, monkeypatch):
    tpl = tmp_path / "sample.btw"
    tpl.write_text("dummy", encoding="utf-8")

    bts._TEMPLATE_FIELD_CACHE.pop(str(tpl), None)
    calls = {"dispatch": 0, "dispatchex": 0, "reset": 0, "printed": 0}

    class StaleFormats:
        def Open(self, path, read_only, password):
            raise RuntimeError("RPC server failed")

    class HealthyFormat:
        def __init__(self):
            self.IdenticalCopiesOfLabel = 0
            self.NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "barcode,123:mrp,99:")
            self.values = {}

        def SetNamedSubStringValue(self, k, v):
            self.values[k] = v

        def PrintOut(self, wait_for_completion, show_status):
            calls["printed"] += 1
            return 0

        def Close(self, save_changes):
            pass

    class HealthyFormats:
        def Open(self, path, read_only, password):
            return HealthyFormat()

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=StaleFormats())

        def DispatchEx(self, progid):
            calls["dispatchex"] += 1
            return SimpleNamespace(Visible=False, Formats=HealthyFormats())

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    result = bts.print_with_named_substrings(str(tpl), {"barcode": "ABC123", "mrp": "199"}, copies=2)
    assert result["printed"] is True
    assert result["copies"] == 2
    assert calls == {"dispatch": 1, "dispatchex": 1, "reset": 1, "printed": 1}


def test_extract_does_not_retry_when_no_named_fields(tmp_path, monkeypatch):
    tpl = tmp_path / "empty_fields.btw"
    tpl.write_text("dummy", encoding="utf-8")

    calls = {"dispatch": 0, "reset": 0}

    class EmptyFormat:
        NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "")

        def Close(self, save_changes):
            pass

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=SimpleNamespace(Open=lambda *a: EmptyFormat()))

        def DispatchEx(self, progid):
            raise AssertionError("DispatchEx should not be called for non-retryable template error")

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    with pytest.raises(bts.BarTenderActiveXError, match="No named data sources"):
        bts.extract_named_substring_values(str(tpl))
    assert calls == {"dispatch": 1, "reset": 0}


def test_print_raises_after_exhausting_single_retry(tmp_path, monkeypatch):
    tpl = tmp_path / "broken.btw"
    tpl.write_text("dummy", encoding="utf-8")

    calls = {"dispatch": 0, "dispatchex": 0, "reset": 0}

    class BrokenFormats:
        def Open(self, path, read_only, password):
            raise RuntimeError("boom")

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            calls["dispatch"] += 1
            return SimpleNamespace(Visible=False, Formats=BrokenFormats())

        def DispatchEx(self, progid):
            calls["dispatchex"] += 1
            return SimpleNamespace(Visible=False, Formats=BrokenFormats())

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    with pytest.raises(bts.BarTenderActiveXError, match="Could not open BarTender template"):
        bts.print_with_named_substrings(str(tpl), {"barcode": "ABC123"}, copies=1)
    assert calls == {"dispatch": 1, "dispatchex": 1, "reset": 1}


def test_print_waits_for_spool_and_retries_nonzero_printout_status(tmp_path, monkeypatch):
    tpl = tmp_path / "small_1.btw"
    tpl.write_text("dummy", encoding="utf-8")

    bts._TEMPLATE_FIELD_CACHE.pop(str(tpl), None)
    bts._OPEN_FORMAT_MTIMES.clear()
    wait_flags = []
    calls = {"reset": 0}

    def make_client(return_code: int):
        class StubFormat:
            def __init__(self):
                self.IdenticalCopiesOfLabel = 0
                self.NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "barcode,123:")

            def SetNamedSubStringValue(self, k, v):
                pass

            def PrintOut(self, wait_for_completion, show_status):
                wait_flags.append((wait_for_completion, show_status, return_code))
                return return_code

            def Close(self, save_changes):
                pass

        return SimpleNamespace(
            Visible=False,
            Formats=SimpleNamespace(Open=lambda *a: StubFormat()),
        )

    class MixedClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            return make_client(2)

        def DispatchEx(self, progid):
            return make_client(0)

    @contextmanager
    def fake_com_session():
        yield MixedClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(
        bts,
        "_reset_bartender_engine",
        lambda bt_app, constants: calls.__setitem__("reset", calls["reset"] + 1),
    )

    result = bts.print_with_named_substrings(str(tpl), {"barcode": "V9WFM"}, copies=1)
    assert result["printed"] is True
    assert wait_flags == [(True, False, 2), (True, False, 0)]
    assert calls["reset"] == 1


def test_keep_open_closes_previous_format_only_after_opening_new(tmp_path, monkeypatch):
    tpl_a = tmp_path / "small_1.btw"
    tpl_b = tmp_path / "small_2.btw"
    tpl_a.write_text("a", encoding="utf-8")
    tpl_b.write_text("b", encoding="utf-8")

    bts._TEMPLATE_FIELD_CACHE.pop(str(tpl_a), None)
    bts._TEMPLATE_FIELD_CACHE.pop(str(tpl_b), None)
    bts._OPEN_FORMAT_MTIMES.clear()
    events = []

    class ManagedFormat:
        def __init__(self, path):
            self.FileName = str(path)
            self.IdenticalCopiesOfLabel = 0
            self.NamedSubStrings = SimpleNamespace(GetAll=lambda a, b: "barcode,123:")

        def SetNamedSubStringValue(self, k, v):
            pass

        def PrintOut(self, wait_for_completion, show_status):
            events.append(("print", self.FileName))
            return 0

        def Close(self, save_changes):
            events.append(("close", self.FileName))
            open_formats.items = [f for f in open_formats.items if f is not self]

    class OpenFormatsCollection:
        def __init__(self):
            self.items = []

        @property
        def Count(self):
            return len(self.items)

        def __iter__(self):
            return iter(self.items)

        def Open(self, path, read_only, password):
            for existing in self.items:
                if existing.FileName == path:
                    events.append(("reuse", path))
                    return existing
            events.append(("open", path))
            fmt = ManagedFormat(path)
            self.items.append(fmt)
            assert self.Count >= 1
            return fmt

    open_formats = OpenFormatsCollection()
    app = SimpleNamespace(Visible=False, Formats=open_formats)

    class PersistentClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            return app

    @contextmanager
    def fake_com_session():
        yield PersistentClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)

    bts.print_with_named_substrings(str(tpl_a), {"barcode": "V9WFM"}, copies=1)
    assert open_formats.Count == 1
    bts.print_with_named_substrings(str(tpl_b), {"barcode": "4KMGLK"}, copies=1)
    assert open_formats.Count == 1
    assert ("open", str(tpl_b)) in events
    assert ("close", str(tpl_a)) in events
    assert events.index(("open", str(tpl_b))) < events.index(("close", str(tpl_a)))


def test_validate_template_barcode_fit_blocks_empty_and_allows_nonblocking_prints():
    with pytest.raises(bts.BarTenderActiveXError, match="empty"):
        bts.validate_template_barcode_fit("small_1.btw", {"barcode": "   "})

    bts.validate_template_barcode_fit(r"C:\s2\bartender_templates\R Band.btw", {"barcode": "L7BJKMJ8"})
    bts.validate_template_barcode_fit(r"C:\s2\bartender_templates\R Band.btw", {"barcode": "AB3CD7E"})
    bts.validate_template_barcode_fit(r"C:\s2\bartender_templates\R Band.btw", {"barcode": "12345678"})
    bts.validate_template_barcode_fit(r"C:\s2\bartender_templates\small_2.btw", {"barcode": "L7BJKMJ8"})


def test_narrow_template_defaults_gt7_to_6_char_barcode(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db import Base
    from app.models import TemplateMaster
    from app.services.barcode_service import _barcode_length, assign_barcode
    from app.services.workflow.print_orchestration_service import PrintNewStockInput, process_new_stock_print

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    tpl = TemplateMaster(
        template_id="R_BAND_TEST",
        template_name="R Band",
        bartender_file_path=__file__,
        required_fields="mrp,barcode,coded_price",
        barcode_sample_value="12345678",
        active_status=True,
    )
    # Use a narrow template filename while keeping an existing file path check satisfied
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        rband_file = Path(td) / "R Band.btw"
        rband_file.write_text("dummy", encoding="utf-8")
        tpl.bartender_file_path = str(rband_file)
        db.add(tpl)
        db.commit()
        db.refresh(tpl)

        assert _barcode_length(tpl) == 6
        assert len(assign_barcode(db, template=tpl)) == 6

        created = {}

        def fake_create_job(db_arg, variant, template, copies):
            created["barcode"] = variant.barcode
            return SimpleNamespace(id=1, variant_id=variant.id, variant=variant, status="printed", error_message=None)

        monkeypatch.setattr("app.services.workflow.print_orchestration_service.create_print_job", fake_create_job)
        process_new_stock_print(
            db,
            PrintNewStockInput(
                workflow_mode="print",
                existing_variant_id="",
                family_id="",
                family_name="Test Band",
                category="cosmetics",
                barcode="L7BJKMJ8",
                brand="",
                item_display_name="Test Band",
                article_no="",
                size="",
                batch_no="",
                expiry="",
                mrp="49",
                selling_price="35",
                coded_price="TXK",
                extra_field_values="{}",
                selected_price_code_key="",
                print_without_billing_price=False,
                force_new_barcode=False,
                template_id=tpl.id,
                copies=1,
                manual_barcode_override=False,
            ),
        )
        assert len(created["barcode"]) == 6
    db.close()


def test_ensure_windows_printer_ready_resumes_paused_and_rejects_missing(monkeypatch):
    calls = {"resumed": 0, "closed": 0}

    class FakeWin32Print:
        def OpenPrinter(self, name, defaults=None):
            if name == "MissingPrinter":
                raise OSError(1801, "The printer name is invalid")
            return f"handle:{name}:{bool(defaults)}"

        def GetPrinter(self, handle, level):
            if calls["resumed"] == 0:
                return {"Status": bts._PRINTER_STATUS_PAUSED}
            return {"Status": 0}

        def SetPrinter(self, handle, level, data, cmd):
            if cmd == bts._PRINTER_CONTROL_RESUME:
                calls["resumed"] += 1

        def ClosePrinter(self, handle):
            calls["closed"] += 1

    monkeypatch.setattr(bts, "win32print", FakeWin32Print())
    monkeypatch.setattr(bts.os, "name", "nt")

    bts._ensure_windows_printer_ready(SimpleNamespace(PrintSetup=SimpleNamespace(Printer="SNBC TVSE LP 46 NEO BPLE")))
    assert calls["resumed"] == 1
    assert calls["closed"] == 2

    missing_exc = OSError("The printer name is invalid")
    missing_exc.winerror = 1801

    class MissingWin32Print(FakeWin32Print):
        def OpenPrinter(self, name):
            raise missing_exc

    monkeypatch.setattr(bts, "win32print", MissingWin32Print())
    with pytest.raises(bts.BarTenderActiveXError, match="was not found in Windows"):
        bts._ensure_windows_printer_ready(SimpleNamespace(PrintSetup=SimpleNamespace(Printer="MissingPrinter")))


def test_redirect_and_phone_json_expose_pending_csv_fallback_errors():
    from app.services.workflow.print_service import new_stock_print_redirect_url
    from app.routes.workflow import _print_status_message

    job = SimpleNamespace(
        id=42,
        variant_id=9,
        status="pending",
        error_message="ActiveX failed: Could not open BarTender template.",
    )
    tpl = SimpleNamespace(id=26)
    url = new_stock_print_redirect_url(job, tpl, "clothes")
    assert "print_error=" in url

    msg = _print_status_message(SimpleNamespace(get=lambda cls, jid: job), 42)
    assert msg is None


def test_five_digit_template_sample_produces_five_digit_barcodes_even_with_long_override(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db import Base
    from app.models import TemplateMaster
    from app.services.barcode_service import _barcode_length, assign_barcode
    from app.services.workflow.print_orchestration_service import PrintNewStockInput, process_new_stock_print

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        small_btw = tmp_path / "small_1.btw"
        small_btw.write_text("dummy", encoding="utf-8")
        tpl = TemplateMaster(
            template_id="SMALL_5_TEST",
            template_name="Small 5 Digit",
            bartender_file_path=str(small_btw),
            required_fields="mrp,barcode,coded_price",
            barcode_sample_value="12345",
            active_status=True,
        )
        db.add(tpl)
        db.commit()
        db.refresh(tpl)

        assert _barcode_length(tpl) == 5
        assert len(assign_barcode(db, template=tpl)) == 5

        created = {}

        def fake_create_job(db_arg, variant, template, copies):
            created["barcode"] = variant.barcode
            return SimpleNamespace(id=1, variant_id=variant.id, variant=variant, status="printed", error_message=None)

        monkeypatch.setattr("app.services.workflow.print_orchestration_service.create_print_job", fake_create_job)
        process_new_stock_print(
            db,
            PrintNewStockInput(
                workflow_mode="print",
                existing_variant_id="",
                family_id="",
                family_name="Test 5-Digit Item",
                category="cosmetics",
                barcode="L7BJKMJ8",
                brand="",
                item_display_name="Test 5-Digit Item",
                article_no="",
                size="",
                batch_no="",
                expiry="",
                mrp="49",
                selling_price="35",
                coded_price="TXK",
                extra_field_values="{}",
                selected_price_code_key="",
                print_without_billing_price=False,
                force_new_barcode=False,
                template_id=tpl.id,
                copies=1,
                manual_barcode_override=False,
            ),
        )
        assert len(created["barcode"]) == 5
    finally:
        db.close()


def test_dirty_format_reset_on_extract_named_substring_values(monkeypatch, tmp_path):
    btw = tmp_path / "five_digit.btw"
    btw.write_text("dummy", encoding="utf-8")

    bts._TEMPLATE_FIELD_CACHE.clear()
    bts._DIRTY_PRINT_FORMATS.clear()
    bts._OPEN_FORMAT_MTIMES.clear()

    state = {"sub_value": "12345", "resets": 0, "closed": 0}

    class FakeFormat:
        def __init__(self):
            self.FileName = str(btw)
            self.IdenticalCopiesOfLabel = 0
            self.NamedSubStrings = SimpleNamespace(
                GetAll=lambda a, b: f"barcode,{state['sub_value']}:mrp,99:"
            )

        def SetNamedSubStringValue(self, k, v):
            if k == "barcode":
                state["sub_value"] = v

        def PrintOut(self, wait_for_completion, show_status):
            return 0

        def Close(self, save_changes):
            state["closed"] += 1
            state["sub_value"] = "12345"

    class OpenFormatsCollection:
        def __init__(self):
            self.items = []

        @property
        def Count(self):
            return len(self.items)

        def __iter__(self):
            return iter(self.items)

        def Open(self, path, read_only, password):
            for existing in self.items:
                if existing.FileName == path:
                    return existing
            fmt = FakeFormat()
            self.items.append(fmt)
            return fmt

    open_formats = OpenFormatsCollection()

    def fake_reset(bt_app, constants):
        state["resets"] += 1
        bts._OPEN_FORMAT_MTIMES.clear()
        bts._DIRTY_PRINT_FORMATS.clear()
        for existing in list(open_formats.items):
            existing.Close(1)
        open_formats.items.clear()

    class FakeClient:
        constants = SimpleNamespace(btDoNotSaveChanges=1)

        def Dispatch(self, progid):
            return SimpleNamespace(Visible=False, Formats=open_formats)

        def DispatchEx(self, progid):
            return SimpleNamespace(Visible=False, Formats=open_formats)

    @contextmanager
    def fake_com_session():
        yield FakeClient()

    monkeypatch.setattr(bts, "_com_session", fake_com_session)
    monkeypatch.setattr(bts, "_reset_bartender_engine", fake_reset)

    bts.print_with_named_substrings(str(btw), {"barcode": "999999"}, copies=1)
    assert state["sub_value"] == "999999"

    extracted = bts.extract_named_substring_values(str(btw))
    assert extracted["barcode"] == "12345"
    assert state["resets"] == 1
    assert state["closed"] >= 1


def test_receiving_refresh_fields_ctrl_f_and_template_barcode_info(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import Base, get_db
    from app.main import app
    from app.models import TemplateMaster
    from app.schemas import ReceivingSessionCreate
    from app.services.receiving_service import create_receiving_session, get_or_create_supplier
    from app.services.workflow import template_field_service

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    supplier = get_or_create_supplier(db, "Test Supplier")
    session = create_receiving_session(db, ReceivingSessionCreate(supplier_id=supplier.id))

    btw = tmp_path / "sticker_5.btw"
    btw.write_text("dummy", encoding="utf-8")
    tpl = TemplateMaster(
        template_id="STICKER_5_ROUTE",
        template_name="Sticker 5 Test",
        bartender_file_path=str(btw),
        required_fields="barcode,mrp",
        semantic_mappings='{"barcode": "barcode", "mrp": "mrp"}',
        active_status=True,
    )
    db.add(tpl)
    db.commit()
    db.refresh(tpl)

    monkeypatch.setattr(
        template_field_service,
        "extract_named_substring_values",
        lambda path: {"barcode": "12345", "item_name": "Demo", "mrp": "99"},
    )
    monkeypatch.setattr("app.services.template_folder_service.BARTENDER_TEMPLATES_DIR", tmp_path)

    def _override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(app)
        opened_paths = []
        monkeypatch.setattr("app.routes.receiving.os.startfile", lambda p: opened_paths.append(p), raising=False)
        open_res = client.post(f"/receiving/templates/{tpl.id}/open")
        assert open_res.status_code == 200
        assert open_res.json()["ok"] is True
        assert opened_paths == [str(btw)]

        res = client.post(f"/receiving/templates/{tpl.id}/refresh-fields")
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["template"]["barcode_length"] == 5
        assert data["template"]["barcode_sample_value"] == "12345"
        assert "5-digit barcode" in data["message"]

        rec = client.get(f"/receiving/{session.id}")
        assert rec.status_code == 200
        assert 'id="grid-open-template-btn"' in rec.text
        assert 'id="grid-refresh-fields-btn"' in rec.text
        assert 'id="grid-template-actions"' in rec.text
        assert "event.ctrlKey" in rec.text and ".select()" in rec.text

        tpl_page = client.get("/templates")
        assert tpl_page.status_code == 200
        assert "Barcode: 5 chars (sample: 12345)" in tpl_page.text

        pos_page = client.get("/pos")
        assert pos_page.status_code == 200
        assert "focusPosSearchAndSelect" in pos_page.text
    finally:
        app.dependency_overrides.pop(get_db, None)
        db.close()

