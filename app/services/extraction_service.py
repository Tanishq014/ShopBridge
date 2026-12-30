import json
import uuid
import time
import re
from datetime import datetime, timezone
from typing import Any
from sqlalchemy.orm import Session
from fastapi import BackgroundTasks

from app.models import ExtractionJob, ReceivingSession, ReceivingItem, Supplier, TemplateMaster, SupplierExtractionExample
from app.extraction.gemini_provider import GeminiProvider
from app.services.workflow.label_draft_service import format_billing_item_title_case

def clean_suggested_billing_item(val: str | None) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None

    # 1. Strip pack/piece expressions like: 4PC, 2PC, 3PC, 3PCS, 12PCS, 4 PC, 2 PIECES, 3-PC
    s = re.sub(r'(?i)\b\d+[\s\-]*(?:pcs?|pieces?|pk|pack)\b', '', s)
    
    # 2. Strip combo/set additions like: 4+1, 6+2, 6+1, 4 + 1
    s = re.sub(r'\b\d+\s*\+\s*\d+\b', '', s)
    
    # 3. Strip standalone expressions like "SET OF 3", "PACK OF 2"
    s = re.sub(r'(?i)\b(?:set|pack|pk)\s+of\s+\d+\b', '', s)

    # 4. Strip standalone packaging words like "SHRINK"
    s = re.sub(r'(?i)\bshrink\b', '', s)
    
    # 5. Clean up dangling punctuation, empty parentheses, extra spaces
    s = re.sub(r'\(\s*\)', '', s)
    s = re.sub(r'[\s\-_/]+$', '', s)
    s = re.sub(r'^[\s\-_/]+', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    
    return s or None


_SOURCE_FIELD_ALIASES = {
    "source_row_number": "source_row_number",
    "bill_serial_no": "source_row_number",
    "serial_no_row": "source_row_number",
    "sr_no": "source_row_number",
    "srno": "source_row_number",
    "sno": "source_row_number",
    "serial_number": "serial_number",
    "raw_description": "raw_description",
    "normalized_description": "normalized_description",
    "suggested_billing_item": "suggested_billing_item",
    "billing_item": "suggested_billing_item",
    "quantity": "quantity",
    "unit": "unit",
    "purchase_rate": "purchase_rate",
    "mrp": "mrp",
    "supplier_product_code": "supplier_product_code",
    "hsn_code": "hsn_code",
    "line_amount": "line_amount",
    "brand": "brand",
    "size": "size",
    "color": "color",
    "article_number": "article_number",
    "article_no": "article_number",
    "article": "article_number",
    "batch_number": "batch_number",
    "batch_no": "batch_number",
    "expiry": "expiry",
    "manufacturer": "manufacturer",
    "design": "design",
    "model_no": "model_no",
    "discount": "discount",
}


def _safe_extracted_val(field: Any) -> Any:
    if field is None:
        return None
    v = field.value if hasattr(field, "value") else field
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _safe_extracted_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.replace(",", "").strip())
        except ValueError:
            return None
    return None


def _is_dozen_unit(unit_raw: str | None) -> bool:
    if not unit_raw:
        return False
    cleaned = re.sub(r"[^A-Za-z]", "", str(unit_raw)).upper()
    return cleaned.startswith("DOZ") or cleaned in {"DZN", "DZ"}


def _apply_structured_column_mappings(
    row: Any,
    structured_aliases: dict[str, str] | None,
    custom_attrs: dict[str, Any],
    r_item: ReceivingItem,
) -> None:
    """Apply explicit user column mappings (target -> Gemini/invoice source field)."""
    if not structured_aliases or not isinstance(structured_aliases, dict):
        return

    for raw_target, raw_source in structured_aliases.items():
        if not raw_target or not raw_source:
            continue
        target = str(raw_target).strip().lower()
        source_norm = re.sub(r"[^a-z0-9]+", "_", str(raw_source).strip().lower()).strip("_")
        source_attr = _SOURCE_FIELD_ALIASES.get(source_norm)
        if not source_attr:
            continue

        mapped_val = _safe_extracted_val(getattr(row, source_attr, None))
        if mapped_val is None or str(mapped_val).strip() == "":
            continue

        if target == "billing_item":
            cleaned = clean_suggested_billing_item(str(mapped_val))
            r_item.billing_item = format_billing_item_title_case(cleaned or str(mapped_val))
        elif target == "supplier_product_code":
            r_item.supplier_product_code = str(mapped_val).strip()
        elif target == "hsn_code":
            r_item.hsn_code = str(mapped_val).strip()
        elif target == "mrp":
            num = _safe_extracted_float(mapped_val)
            if num is not None:
                r_item.mrp = num
        elif target == "purchase_rate":
            num = _safe_extracted_float(mapped_val)
            if num is not None:
                r_item.purchase_rate = num
        elif target == "landing_price":
            num = _safe_extracted_float(mapped_val)
            if num is not None:
                r_item.landing_price = num
        elif target == "discount":
            num = _safe_extracted_float(mapped_val)
            if num is not None:
                r_item.discount = num
                custom_attrs["discount"] = mapped_val
        elif target in ("article", "article_no", "article_number"):
            custom_attrs["article_no"] = str(mapped_val).strip()
        elif target in ("batch", "batch_no", "batch_number"):
            custom_attrs["batch_no"] = str(mapped_val).strip()
        elif target in ("serial", "serial_no", "serial_number"):
            custom_attrs["serial_no"] = str(mapped_val).strip()
        else:
            custom_attrs[target] = mapped_val


def _build_receiving_item_from_row(
    *,
    session_id: int,
    bill_row_idx: int,
    current_page_number: int,
    preferred_template_id: int | None,
    row: Any,
    structured_aliases: dict[str, str] | None,
) -> ReceivingItem:
    custom_attrs: dict[str, Any] = {}
    for key in [
        "brand",
        "size",
        "color",
        "article_number",
        "batch_number",
        "expiry",
        "serial_number",
        "manufacturer",
        "design",
        "model_no",
        "discount",
    ]:
        val = getattr(row, key, None)
        extracted_v = _safe_extracted_val(val)
        if val is not None and extracted_v is not None:
            target_key = key
            if key == "article_number":
                target_key = "article_no"
            elif key == "batch_number":
                target_key = "batch_no"
            elif key == "serial_number":
                target_key = "serial_no"
            custom_attrs[target_key] = extracted_v

    raw_desc_val = _safe_extracted_val(row.raw_description)
    norm_desc_val = _safe_extracted_val(row.normalized_description)
    suggested_val = _safe_extracted_val(row.suggested_billing_item)
    cleaned_billing = clean_suggested_billing_item(str(suggested_val)) if suggested_val is not None else None
    formatted_billing = format_billing_item_title_case(cleaned_billing) if cleaned_billing else None

    src_row_val = _safe_extracted_val(row.source_row_number)
    sup_code_val = _safe_extracted_val(row.supplier_product_code)
    hsn_val = _safe_extracted_val(row.hsn_code)

    r_item = ReceivingItem(
        session_id=session_id,
        template_id=preferred_template_id,
        bill_row_number=bill_row_idx,
        source_row_number=str(src_row_val) if src_row_val is not None else None,
        source_row_inferred=False,
        source_page_number=current_page_number,
        raw_description=str(raw_desc_val) if raw_desc_val is not None else None,
        normalized_description=str(norm_desc_val)
        if norm_desc_val is not None
        else (str(raw_desc_val) if raw_desc_val is not None else None),
        billing_item=formatted_billing,
        supplier_product_code=str(sup_code_val) if sup_code_val is not None else None,
        hsn_code=str(hsn_val) if hsn_val is not None else None,
    )

    unit_raw_val = _safe_extracted_val(row.unit)
    unit_raw = str(unit_raw_val).strip() if unit_raw_val is not None else None
    expected_qty_val = _safe_extracted_float(_safe_extracted_val(row.quantity))
    purchase_rate_val = _safe_extracted_float(_safe_extracted_val(row.purchase_rate))
    mrp_val = _safe_extracted_float(_safe_extracted_val(row.mrp))
    discount_val = _safe_extracted_float(_safe_extracted_val(row.discount))
    line_amount_val = _safe_extracted_float(_safe_extracted_val(row.line_amount))

    if _is_dozen_unit(unit_raw):
        if expected_qty_val is not None:
            expected_qty_val = expected_qty_val * 12
            if expected_qty_val.is_integer():
                expected_qty_val = float(int(expected_qty_val))
        if purchase_rate_val is not None and purchase_rate_val > 0:
            purchase_rate_val = round(purchase_rate_val / 12, 2)
        if mrp_val is not None and mrp_val > 0:
            mrp_val = round(mrp_val / 12, 2)
        unit_raw = "PCS"

    r_item.expected_qty = expected_qty_val
    r_item.unit = unit_raw
    r_item.purchase_rate = purchase_rate_val
    r_item.mrp = mrp_val
    r_item.discount = discount_val
    r_item.line_amount = line_amount_val

    # Apply explicit supplier column mappings before deriving landing_price
    _apply_structured_column_mappings(row, structured_aliases, custom_attrs, r_item)

    if r_item.landing_price is None:
        if r_item.line_amount is not None and r_item.expected_qty is not None and float(r_item.expected_qty) > 0:
            r_item.landing_price = round(float(r_item.line_amount) / float(r_item.expected_qty), 2)
        elif r_item.purchase_rate is not None and r_item.discount is not None:
            r_item.landing_price = round(float(r_item.purchase_rate) * (1.0 - float(r_item.discount) / 100.0), 2)
        elif r_item.purchase_rate is not None:
            r_item.landing_price = float(r_item.purchase_rate)

    r_item.extracted_attributes = json.dumps(custom_attrs)
    r_item.extracted_payload = row.model_dump_json()
    r_item.extraction_confidence = 0.0
    return r_item

def start_extraction_job(
    db: Session,
    session_id: int,
    file_paths: list[str],
    mime_type: str,
    background_tasks: BackgroundTasks
) -> ExtractionJob:
    # 1. Create the ExtractionJob in DB
    job = ExtractionJob(
        session_id=session_id,
        provider="Gemini",
        status="PENDING",
        started_at=datetime.now(timezone.utc).replace(tzinfo=None)
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    # 2. Enqueue the background task
    background_tasks.add_task(
        _run_extraction_task,
        job_id=job.id,
        session_id=session_id,
        file_paths=file_paths,
        mime_type=mime_type
    )
    
    return job

def _run_extraction_task(job_id: int, session_id: int, file_paths: list[str], mime_type: str):
    # This needs its own DB session since it runs in the background
    from app.db import SessionLocal
    db = SessionLocal()
    job = None
    try:
        job = db.query(ExtractionJob).get(job_id)
        if not job:
            return
            
        session = db.query(ReceivingSession).get(session_id)
        supplier = session.supplier
        
        # Gather templates
        templates_db = db.query(TemplateMaster).filter(TemplateMaster.active_status == True).all()
        templates_payload = []
        for t in templates_db:
            req_fields = []
            if t.required_fields:
                rf = [f.strip() for f in t.required_fields.split(",") if f.strip()]
                mappings = {}
                if t.semantic_mappings:
                    mappings = json.loads(t.semantic_mappings)
                for f in rf:
                    semantic_key = mappings.get(f, f)
                    req_fields.append({"display": f, "semantic": semantic_key})
            
            templates_payload.append({
                "name": t.template_name,
                "required_fields": req_fields
            })
            
        # Gather supplier knowledge
        structured_aliases = None
        if supplier.structured_aliases:
            structured_aliases = json.loads(supplier.structured_aliases)
            
        extraction_notes = supplier.extraction_notes
        
        # Gather few shot
        examples_db = db.query(SupplierExtractionExample).filter(
            SupplierExtractionExample.supplier_id == supplier.id,
            SupplierExtractionExample.approved_by_user == True
        ).order_by(SupplierExtractionExample.created_at.desc()).limit(20).all()
        
        few_shot_examples = []
        for ex in examples_db:
            ex_dict = {
                "raw_description": ex.raw_description,
                "normalized_description": ex.normalized_description,
                "suggested_billing_item": ex.billing_item,
            }
            if ex.attributes:
                ex_dict["attributes"] = json.loads(ex.attributes)
            few_shot_examples.append(ex_dict)
            
        provider = GeminiProvider()
        job.provider_version = provider.provider_version
        job.status = "PROCESSING"
        db.commit()
        
        result = provider.extract_invoice(
            file_paths=file_paths,
            mime_type=mime_type,
            templates=templates_payload,
            structured_aliases=structured_aliases,
            extraction_notes=extraction_notes,
            few_shot_examples=few_shot_examples
        )
        
        # Update Job
        job.status = "COMPLETED"
        job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        job.tokens_used = result.tokens_used
        job.cost = result.cost
        job.input_pages = result.input_pages
        job.raw_provider_response = result.raw_provider_response
        
        duration = (job.completed_at - job.started_at).total_seconds() if job.started_at else 0.0
        row_count = 0
        if result.document:
            for page in result.document.pages:
                row_count += len(page.rows)
                
        print(f"\n[🚀 {provider.provider_name} EXTRACTION COMPLETED]")
        print(f"   Model: {job.provider_version}")
        print(f"   Rows Extracted: {row_count}")
        print(f"   Tokens Used: {result.tokens_used} (Input: {result.prompt_tokens}, Output: {result.candidate_tokens})")
        print(f"   Duration: {duration:.2f}s\n")
        
        preferred_template_id = None
        if supplier.invoice_profile:
            try:
                prof = json.loads(supplier.invoice_profile)
                preferred_template_id = prof.get("preferred_template_id")
            except:
                pass
        
        # Insert ReceivingItems
        from sqlalchemy import func
        max_row = db.query(func.max(ReceivingItem.bill_row_number)).filter(ReceivingItem.session_id == session_id).scalar() or 0
        max_page = db.query(func.max(ReceivingItem.source_page_number)).filter(ReceivingItem.session_id == session_id).scalar() or 0
        
        bill_row_idx = max_row + 1
        if result.document:
            for page in result.document.pages:
                current_page_number = max_page + page.page_number
                for row in page.rows:
                    r_item = _build_receiving_item_from_row(
                        session_id=session_id,
                        bill_row_idx=bill_row_idx,
                        current_page_number=current_page_number,
                        preferred_template_id=preferred_template_id,
                        row=row,
                        structured_aliases=structured_aliases,
                    )
                    db.add(r_item)
                    bill_row_idx += 1
            
        db.commit()
        
    except Exception as e:
        if job:
            db.rollback()
            job.status = "FAILED"
            job.error = str(e)
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
    finally:
        db.close()
        for p in file_paths:
            try:
                import os
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
