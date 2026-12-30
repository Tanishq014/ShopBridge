import json
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.extraction.provider import ExtractedRow, GroundedField
from app.main import app
from app.models import ReceivingItem, ReceivingSession, Supplier, TemplateMaster
from app.services.extraction_service import _build_receiving_item_from_row
from app.services.workflow.label_draft_service import resolve_draft


class TestExtractionImprovements(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = self.SessionLocal()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=self.engine)

    def test_discount_landing_price_and_no_mrp_regex(self):
        row = ExtractedRow(
            source_row_number=GroundedField(value="2"),
            raw_description=GroundedField(value="WICKET SET 635- L"),
            suggested_billing_item="wicket set 3pc",
            quantity=GroundedField(value=6.0),
            unit=GroundedField(value="Pcs."),
            purchase_rate=GroundedField(value=318.0),
            discount=GroundedField(value=5.0),
            line_amount=GroundedField(value=1812.60),
        )
        item = _build_receiving_item_from_row(
            session_id=1,
            bill_row_idx=1,
            current_page_number=1,
            preferred_template_id=None,
            row=row,
            structured_aliases=None,
        )
        self.assertEqual(item.discount, 5.0)
        self.assertEqual(item.landing_price, 302.1)
        self.assertIsNone(item.mrp)  # No regex guessing from numbers in description
        self.assertEqual(item.billing_item, "Wicket Set")

    def test_doze_conversion_computes_per_piece_landing_price(self):
        row = ExtractedRow(
            source_row_number=GroundedField(value="77"),
            raw_description=GroundedField(value="SMILEY BOLL"),
            suggested_billing_item="smiley ball",
            quantity=GroundedField(value=1.0),
            unit=GroundedField(value="Doze"),
            purchase_rate=GroundedField(value=110.0),
            mrp=GroundedField(value=240.0),
            line_amount=GroundedField(value=110.0),
        )
        item = _build_receiving_item_from_row(
            session_id=1,
            bill_row_idx=77,
            current_page_number=3,
            preferred_template_id=None,
            row=row,
            structured_aliases=None,
        )
        self.assertEqual(item.expected_qty, 12.0)
        self.assertEqual(item.unit, "PCS")
        self.assertEqual(item.purchase_rate, 9.17)
        self.assertEqual(item.mrp, 20.0)
        self.assertEqual(item.landing_price, 9.17)
        self.assertEqual(item.billing_item, "Smiley Ball")

    def test_discount_fallback_landing_price_and_billing_mapping(self):
        row = ExtractedRow(
            source_row_number=GroundedField(value="5"),
            raw_description=GroundedField(value="CUSTOM ITEM"),
            quantity=GroundedField(value=4.0),
            unit=GroundedField(value="PCS"),
            purchase_rate=GroundedField(value=250.0),
            discount=GroundedField(value=20.0),
        )
        item = _build_receiving_item_from_row(
            session_id=1,
            bill_row_idx=5,
            current_page_number=1,
            preferred_template_id=None,
            row=row,
            structured_aliases={"billing_item": "raw_description", "article_no": "Bill Serial No"},
        )
        self.assertEqual(item.landing_price, 200.0)
        self.assertEqual(item.billing_item, "Custom Item")
        self.assertEqual(json.loads(item.extracted_attributes)["article_no"], "5")

    def test_column_mapping_source_row_to_article_and_title_case(self):
        supplier = Supplier(
            name="Aggarwal Toy",
            structured_aliases=json.dumps({"article_no": "source_row_number"}),
        )
        template = TemplateMaster(
            template_id="STRUCTURED_ITEM",
            template_name="Structured Item",
            bartender_file_path="structured_item.btw",
            required_fields="family_name,article,mrp,barcode,code",
            active_status=True,
        )
        self.db.add_all([supplier, template])
        self.db.commit()

        session = ReceivingSession(supplier_id=supplier.id, status="DRAFT")
        self.db.add(session)
        self.db.commit()

        row = ExtractedRow(
            source_row_number=GroundedField(value="13"),
            raw_description=GroundedField(value="RANGER JUNGLE SAFARI- C 222"),
            suggested_billing_item="SAFARI TOY",
            quantity=GroundedField(value=2.0),
            unit=GroundedField(value="Pcs."),
            purchase_rate=GroundedField(value=111.0),
            discount=GroundedField(value=10.0),
            mrp=GroundedField(value=222.0),
            line_amount=GroundedField(value=199.80),
        )
        r_item = _build_receiving_item_from_row(
            session_id=session.id,
            bill_row_idx=13,
            current_page_number=1,
            preferred_template_id=template.id,
            row=row,
            structured_aliases=json.loads(supplier.structured_aliases),
        )
        self.db.add(r_item)
        self.db.commit()
        self.db.refresh(r_item)

        self.assertEqual(r_item.billing_item, "Safari Toy")
        self.assertEqual(float(r_item.landing_price), 99.9)
        self.assertEqual(json.loads(r_item.extracted_attributes)["article_no"], "13")

        draft = resolve_draft(self.db, r_item, template_id_override=template.id)
        by_sem = {f.semantic_field: f.value for f in draft.fields}
        self.assertEqual(by_sem["article"], "13")
        self.assertEqual(by_sem["family_name"], "Safari Toy")
        self.assertEqual(by_sem["mrp"], "222")

    def test_save_supplier_ai_settings_and_home_ui(self):
        def override_get_db():
            s = self.SessionLocal()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            client = TestClient(app)
            res = client.post(
                "/receiving/suppliers/ai-settings",
                data={
                    "supplier_name": "aggarwal toy",
                    "extraction_notes": "Map bill serial number to article_number.",
                    "structured_aliases": '{"article_no": "source_row_number"}',
                },
            )
            self.assertEqual(res.status_code, 200)
            payload = res.json()
            self.assertEqual(payload["name"], "aggarwal toy")
            self.assertEqual(
                json.loads(payload["structured_aliases"]),
                {"article_no": "source_row_number"},
            )

            home_res = client.get("/receiving/")
            self.assertEqual(home_res.status_code, 200)
            self.assertIn("Column Mapping", home_res.text)
            self.assertIn("SAVE SUPPLIER SETTINGS", home_res.text)
        finally:
            app.dependency_overrides.clear()
