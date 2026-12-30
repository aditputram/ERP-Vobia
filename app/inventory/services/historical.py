"""Import physically received goods missing from Space. Preview never posts stock."""
import hashlib
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import ZipFile

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.signing import Signer
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from accounts.access import can_access_tab, module_level
from audit.services import record_audit
from master_data.models import SKU, Warehouse
from merchandising.models import IncomingMonthClose
from production.models import ProductionActivity
from purchasing.models import PurchaseOrder, PurchaseOrderLine
from sales.models import SalesOrderLine

from ..models import FIFOLayer, HistoricalInboundBatch, HistoricalReceipt, InventoryMovement
from .fifo import CUTOVER_DATE, rebuild_fifo_for_sku


def may_import(actor, *, approve=False):
    levels = ("approve",) if approve else ("supervisor", "edit", "approve")
    return actor.is_active and can_access_tab(actor, "operation", "inbound") and (
        actor.is_superuser or module_level(actor, "operation") in levels
    )


def parse_rows(blob, scale):
    if scale not in (1, 1000) or len(blob) > 5_000_000:
        raise ValidationError("Pilih satuan COGS dan gunakan XLSX maksimal 5 MB.")
    try:
        with ZipFile(BytesIO(blob)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 30_000_000:
                raise ValidationError("Isi XLSX melebihi 30 MB.")
        workbook = load_workbook(BytesIO(blob), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook["Sheet1"]
            sheet.reset_dimensions()
            data = sheet.iter_rows(max_col=6, values_only=True)
            header = [str(v).strip().lower() for v in next(data)]
            if header != ["delivery date", "sku", "article", "sub varian", "qty", "cogs"]:
                raise ValidationError("Kolom Sheet1 tidak sesuai contoh.")
            rows = []
            for i, values in enumerate(data, 2):
                if i > 5001:
                    raise ValidationError("Maksimal 5.000 baris.")
                if all(v is None for v in values):
                    continue
                day, code, article, size, qty, price = values
                if isinstance(day, datetime):
                    day = day.date()
                try:
                    if not isinstance(day, date):
                        day = date.fromisoformat(str(day).strip())
                    qty, cost = Decimal(str(qty)), Decimal(str(price)) * scale
                    if not (qty.is_finite() and cost.is_finite() and 0 < qty <= 1_000_000
                            and qty == int(qty) and 0 < cost <= 1_000_000_000
                            and cost == cost.quantize(Decimal("0.0001"))):
                        raise ValueError
                    code, article, size = [str(v).strip() if v is not None else "" for v in (code, article, size)]
                    if not (0 < len(code) <= 100 and 0 < len(article) <= 255 and len(size) <= 80):
                        raise ValueError
                except (ValueError, InvalidOperation) as exc:
                    raise ValidationError(
                        f"Baris {i} tidak valid. Cek tanggal, SKU, artikel, Qty bulat dan COGS positif. "
                        "Jika memakai rumus, hitung ulang dan simpan Excel."
                    ) from exc
                rows.append(dict(line=i, day=day.isoformat(), sku=code, article=article,
                                 size=size, qty=int(qty), cost=format(cost, "f")))
        finally:
            workbook.close()
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Tidak bisa membaca XLSX. Pastikan Sheet1 tersedia.") from exc
    if not rows:
        raise ValidationError("Sheet1 kosong.")
    return rows


@transaction.atomic
def stage(upload, scale, actor):
    if not may_import(actor):
        raise PermissionDenied
    if upload.size > 5_000_000 or not upload.name.lower().endswith(".xlsx"):
        raise ValidationError("Gunakan file .xlsx maksimal 5 MB.")
    upload.seek(0)
    blob = upload.read()
    rows = parse_rows(blob, scale)
    batch, new = HistoricalInboundBatch.objects.get_or_create(
        digest=hashlib.sha256(blob).hexdigest(), scale=scale,
        defaults={"filename": upload.name, "uploaded_by": actor, "rows": rows},
    )
    if new:
        record_audit(actor=actor, action="historical_inbound_preview", entity_type="inventory.historicalinboundbatch",
                     entity_id=batch.pk, metadata={"file": batch.filename, "digest": batch.digest,
                                                   "scale": scale, "rows": len(rows)})
    return batch


def _open_orders(ids):
    pending = defaultdict(set)
    lines = PurchaseOrderLine.objects.filter(
        sku_id__in=ids, po__status=PurchaseOrder.Status.RELEASED
    ).select_related("po").prefetch_related("inbound_receipts", "inbound_discrepancies")
    for line in lines:
        used = line.received_before_cutover_qty + sum(x.received_qty for x in line.inbound_receipts.all())
        used += sum(x.quantity for x in line.inbound_discrepancies.all())
        if line.ordered_qty > used:
            pending[line.sku_id].add(line.po.po_number or "PO aktif")
    return pending


def review(batch, only=None):
    grouped = defaultdict(list)
    patterns = Counter()
    for row in batch.rows:
        grouped[row["sku"], date.fromisoformat(row["day"])].append(row)
    for (code, day), rows in grouped.items():
        patterns[code, tuple(sorted(r["qty"] for r in rows))] += 1
    if only is not None:
        grouped = {k: rows for k, rows in grouped.items() if rows[0]["line"] in only}
    codes = {key[0] for key in grouped}
    skus = SKU.objects.select_related("product_variant__product").in_bulk(codes, field_name="sku")
    ids = [obj.pk for obj in skus.values()]
    pending = _open_orders(ids)
    closed = IncomingMonthClose.objects.order_by("-month").values_list("month", flat=True).first()
    receipts = set(InventoryMovement.objects.filter(
        sku_id__in=ids, movement_type__in=["INCOMING", "ADJUSTMENT_IN"]
    ).values_list("sku_id", "movement_date"))
    shipments = set(ProductionActivity.objects.filter(
        po_line__sku_id__in=ids, activity_type="WAREHOUSE_DELIVERY", entry_kind="ACTIVITY"
    ).values_list("po_line__sku_id", "activity_date"))
    posted = {(x.sku_id, x.inbound_date): x for x in batch.receipts.all()}
    prices = defaultdict(dict)
    sales = SalesOrderLine.objects.filter(
        sku_id__in=ids, is_counted=True, retail_price_snapshot__gt=0,
        order__order_date__lte=timezone.localdate(),
    ).exclude(current_status="Retur").order_by("order__order_datetime", "pk")
    for pk, day, retail in sales.values_list("sku_id", "order__order_date", "retail_price_snapshot").iterator():
        prices[pk][day] = retail

    result = []
    for (code, day), rows in grouped.items():
        sku = skus.get(code)
        key = sku.pk if sku else None
        qty = sum(r["qty"] for r in rows)
        pattern = tuple(sorted(r["qty"] for r in rows))
        unit = Decimal(rows[0]["cost"])
        blocked, warnings = [], []
        if not sku:
            blocked.append("SKU tidak ditemukan")
        elif any(r["size"].casefold() != sku.size.strip().casefold() for r in rows):
            blocked.append("Ukuran berbeda dari master")
        elif any(r["article"].casefold() != sku.product_variant.product.name.strip().casefold() for r in rows):
            warnings.append("Nama artikel berbeda dari master")
        if not CUTOVER_DATE < day <= timezone.localdate():
            blocked.append("Tanggal di luar periode operasional")
        if closed and day.replace(day=1) <= closed:
            blocked.append("Periode sudah ditutup")
        if len({r["cost"] for r in rows}) != 1 or qty * unit >= 10**16:
            blocked.append("Periksa COGS per SKU dan tanggal")
        if pending[key]:
            blocked.append("Cocokkan lewat PO " + ", ".join(sorted(pending[key])))
        if (key, day) in receipts or (key, day) in shipments:
            blocked.append("Ada penerimaan, penyesuaian atau pengiriman di tanggal ini")
        elif any(pk == key and d.replace(day=1) == day.replace(day=1) for pk, d in receipts):
            warnings.append("Sudah ada stok masuk di bulan ini")
        if len(set(pattern)) < len(pattern):
            warnings.append("Qty berulang pada ukuran yang sama")
        if patterns[code, pattern] > 1:
            warnings.append("Rincian sama di tanggal lain")
        # Use the latest Sales retail snapshot at receipt, or the first selling day for a new SKU.
        history = prices[key]
        priced = max((dt for dt in history if dt <= day), default=min(history, default=None))
        retail = history.get(priced)
        saved = posted.get((key, day))
        if saved:
            retail = saved.retail_price_snapshot
            priced = None
        if not retail:
            blocked.append("Belum ada harga retail Sales")
        if sku and sku.current_master_cogs and not sku.current_master_cogs / 5 <= unit <= sku.current_master_cogs * 5:
            blocked.append("Cek satuan COGS terhadap master")
        line = rows[0]["line"]
        signature = Signer(salt="inventory.history").signature(
            str((batch.pk, line, key, day, qty, unit, retail, priced, warnings, blocked))
        )
        result.append(dict(line=line, token=f"{line}.{signature}", day=day, sku=sku, code=code,
                           article=rows[0]["article"], lines=[r["line"] for r in rows], qty=qty,
                           detail=" + ".join(str(r["qty"]) for r in rows),
                           unit=unit, retail=retail, priced=priced, cost=qty * unit,
                           blocked=blocked, warnings=warnings, posted=(key, day) in posted))
    return result


@transaction.atomic
def approve(batch_id, tokens, actor, evidence, confirmed, reviewed=False):
    if not may_import(actor, approve=True):
        raise PermissionDenied
    if not confirmed or not evidence.strip() or len(evidence) > 200:
        raise ValidationError("Konfirmasi tanggal terima, QC, Qty, COGS dan referensi bukti wajib diisi.")
    if not 1 <= len(tokens) <= 20 or len(set(tokens)) != len(tokens):
        raise ValidationError("Pilih 1 sampai 20 kelompok unik per persetujuan.")
    try:
        selected = {int(t.split(".")[0]) for t in tokens}
    except ValueError as exc:
        raise ValidationError("Pilihan tidak valid.") from exc
    warehouse = Warehouse.objects.select_for_update().filter(code="MAIN", is_active=True).first()
    if not warehouse:
        raise ValidationError("Gudang utama tidak aktif.")
    batch = HistoricalInboundBatch.objects.select_for_update().get(pk=batch_id)
    codes = [r["sku"] for r in batch.rows if r["line"] in selected]
    list(SKU.objects.select_for_update().filter(sku__in=codes).order_by("pk"))
    rows = review(batch, selected)
    if (len(rows) != len(tokens) or set(tokens) != {r["token"] for r in rows}
            or any(r["blocked"] or r["posted"] for r in rows)):
        raise ValidationError("Pilihan sudah berubah, terblokir atau sudah masuk. Periksa pratinjau terbaru.")
    if not reviewed and any(r["warnings"] for r in rows):
        raise ValidationError("Periksa dan konfirmasi baris bertanda peringatan terlebih dahulu.")

    replay = {}
    for row in sorted(rows, key=lambda r: (r["day"], r["code"])):
        sku, day, qty = row["sku"], row["day"], row["qty"]
        reference = f"HIST-{batch.pk}-{row['line']}"
        movement = InventoryMovement.objects.create(
            movement_key=reference, movement_date=day, movement_type=InventoryMovement.MovementType.INCOMING,
            direction=InventoryMovement.Direction.IN, sku=sku, warehouse=warehouse, quantity=qty,
            allocated_cost=row["cost"], source_reference=reference, evidence_reference=evidence.strip(),
            reason="Penerimaan historis tanpa PO setelah verifikasi Warehouse", posted_by=actor,
        )
        FIFOLayer.objects.create(
            layer_key=reference, sku=sku, source_type=FIFOLayer.SourceType.HISTORICAL,
            source_reference=reference, receipt_date=day, original_qty=qty, remaining_qty=qty,
            unit_cost=row["unit"], opening_movement=movement,
        )
        receipt = HistoricalReceipt.objects.create(
            batch=batch, sku=sku, inbound_date=day, received_qty=qty, unit_cost=row["unit"],
            retail_price_snapshot=row["retail"], movement=movement, evidence=evidence.strip(),
            source_rows=row["lines"], approved_by=actor,
        )
        record_audit(
            actor=actor, action="historical_inbound_approved", entity_type="inventory.historicalreceipt",
            entity_id=receipt.pk, reason=evidence.strip(),
            after_values={"reference": reference, "sku": sku.sku, "date": day.isoformat(), "qty": qty,
                          "unit_cost": str(row["unit"]), "retail": str(row["retail"]),
                          "sales_date": row["priced"].isoformat(), "warnings": row["warnings"],
                          "rows": row["lines"], "scale": batch.scale, "digest": batch.digest},
        )
        replay.setdefault(sku, movement)
    for sku, movement in replay.items():
        if InventoryMovement.objects.filter(sku=sku, direction="OUT", movement_date__gte=movement.movement_date).exists():
            rebuild_fifo_for_sku(sku=sku, actor=actor, reason=f"Inbound historis {batch.pk}",
                                 resolution_movement=movement)
    return sum(r["qty"] for r in rows)
