"""Synthetic QAT-0042 sample. Use the same import services as production."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.mes import MESConnection, MESSyncJob
from app.models.plm import PLMConnection, PLMSyncJob
from app.models.supplier import Supplier
from app.services.erp_service import ERPIngestionService
from app.services.mes_service import MESIngestionService
from app.services.plm_service import PLMIngestionService


async def seed_trace(db, factory, line, actor, *, inspection=None):
    scope = dict(factory_id=factory, product_line_code=line)
    connections = [model(name=f"Trace {model.__name__}", connector_type="rest", created_by=actor, **scope)
                   for model in (ERPConnection, MESConnection, PLMConnection)]
    erp, mes, plm = connections
    if inspection is None:
        supplier = Supplier(factory_id=factory, supplier_no="SUP-0028", name="华东精密密封件",
                            short_name="华东精密", product_scope=line, created_by=actor)
    else:
        supplier = await db.get(Supplier, inspection.supplier_id)
    material = inspection.part_no if inspection else "MAT-SR42"
    db.add_all([supplier, *connections])
    await db.flush()
    now = datetime.now(UTC)
    for model, parent, types in [
        (ERPSyncJob, erp, ["suppliers", "purchase_orders"]),
        (MESSyncJob, mes, ["production_orders", "scrap_records"]),
        (PLMSyncJob, plm, ["part", "change_order"]),
    ]:
        for name in types:
            db.add(model(connection_id=parent.connection_id, factory_id=factory, data_type=name,
                         completed_at=now, next_run_at=now + timedelta(hours=1), status="completed"))
    await db.flush()
    for kind, item in [
        ("suppliers", dict(name=supplier.name, tax_id="PRIVATE")),
        ("purchase_orders", dict(po_number="PO-2026-0812", lot_no="L1120", material_code=material,
                                 receipt_no="GR-2026-1120", received_quantity=500, status="received",
                                 actual_delivery_date="2026-11-20", unit_price=9999)),
    ]:
        result = await ERPIngestionService.ingest(db, dict(
            connection_id=str(erp.connection_id), data_type=kind,
            items=[dict(item, external_id=kind, supplier_code=supplier.supplier_no)],
        ))
        assert result["results"][0]["status"] == "success"
    po = await db.scalar(select(ERPPurchaseOrder).where(ERPPurchaseOrder.connection_id == erp.connection_id))
    source = dict(erp_purchase_order_id=str(po.po_id), purchase_order_no=po.po_number, purchase_order_line="1",
                  lot_no=po.lot_no, factory_id=str(factory), product_line_code=line, receipt_no="GR-2026-1120",
                  receipt_line="1", verification_status="verified")
    started = datetime(2026, 11, 23, 9, tzinfo=UTC)
    if inspection is None:
        inspection = IqcInspection(inspection_no=f"IQC-TRACE-{uuid4().hex[:8]}", supplier_id=supplier.supplier_id,
                                   part_no=po.material_code, lot_no=po.lot_no, lot_qty=500, sample_qty=32, defect_qty=3,
                                   judged_by=actor, judged_at=started - timedelta(days=2), status="judged",
                                   inspection_result="rejected", **scope)
        db.add(inspection)
    inspection.workflow_data = {**(inspection.workflow_data or {}), "receipt_source": source}
    await db.flush()
    order = dict(connection_id=mes.connection_id, order_no="WO-2026-0420", source_updated_at=started)
    await MESIngestionService.ingest(db, dict(
        **order, data_type="production_order", started_at=started, actual_qty=240, product_model="PV-42",
        status="completed", process_route="030 密封装配", raw_data={
            "input_lots": [{"material_code": po.material_code, "lot_no": po.lot_no}],
            "production_lot": "P1123", "station_code": "030", "equipment_code": "F-03", "secret": "PRIVATE",
        },
    ))
    await MESIngestionService.ingest(db, dict(
        **order, data_type="scrap_record", external_id="NG-1", recorded_at=started + timedelta(hours=2),
        equipment_code="LT-07", defect_type="气密异常", defect_qty=12, total_qty=240,
    ))
    ingest = PLMIngestionService(db)
    change_at = "2026-11-26T00:00:00+08:00"
    for revision, start, end in [("Rev.A", "2026-01-01T00:00:00Z", change_at), ("Rev.B", change_at, None)]:
        await ingest.ingest(dict(
            connection_id=plm.connection_id, product_line_code=line, data_type="part", external_id=revision,
            part_number=po.material_code, drawing_no="DWG-SR42", revision=revision, status="released",
            effective_from=start, effective_to=end,
        ))
    await ingest.ingest(dict(
        connection_id=plm.connection_id, product_line_code=line, data_type="change_order", external_id="CO-1",
        change_number="ECN-2026-0142", status="implemented", title="增加截面直径测量位置说明",
        actual_implementation_date=change_at, affected_part_numbers=[po.material_code], to_revision="Rev.B",
    ))
    return erp, mes, plm
