from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from audit.models import AuditEvent
from merchandising.models import IncomingMonthClose
from merchandising.services.incoming_actuals import live_incoming_actuals, report_cost_actuals
from purchasing.models import PurchaseOrder
from . import tests as fixtures
from .models import FIFOLayer, HistoricalReceipt, InventoryMovement
from .services.fifo import post_sales_out
from .services.historical import approve, review, stage


def file(*rows):
    book = Workbook()
    book.active.title = "Sheet1"
    book.active.append(["Delivery Date", "SKU", "Article", "Sub Varian", "Qty", "COGS"])
    for row in rows:
        book.active.append(row)
    out = BytesIO()
    book.save(out)
    return SimpleUploadedFile("inbound.xlsx", out.getvalue())


@patch("inventory.services.historical.timezone.localdate", return_value=date(2026, 12, 30))
class HistoricalTests(TestCase):
    _sales_line = fixtures.InventoryWorkflowTests._sales_line

    def setUp(self):
        fixtures.InventoryWorkflowTests.setUp(self)
        self.po.status = PurchaseOrder.Status.CANCELLED
        self.po.save()
        self.line = self._sales_line(quantity=2)
        self.client.force_login(self.user)
        self.row = [date(2026, 8, 15), "SKU-1", "Product", "", 7, 61.533]
        self.batch = stage(file(self.row), 1000, self.user)

    def test_preview_and_duplicate_file_no_stock(self, _):
        self.assertEqual(self.client.get(reverse("inventory:historical")).status_code, 200)
        response = self.client.post(reverse("inventory:historical"), {"workbook":file(self.row), "scale":"1000"}, follow=True)
        self.assertContains(response, "SKU-1")
        self.assertContains(response, "Setujui dan masukkan stok")
        upload = file(self.row)
        self.assertEqual(stage(upload, 1000, self.user).pk, stage(upload, 1000, self.user).pk)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_historical_fifo_reports_export_and_replay(self, _):
        sale = post_sales_out(self.line, self.user)
        preview = review(self.batch)[0]
        self.assertFalse(preview["blocked"])
        self.assertEqual(preview["unit"], 61533)
        url = reverse("inventory:historical_approve", args=[self.batch.pk])
        values = {"selection": [preview["token"]], "evidence":"GRN-A", "confirmed":"yes"}
        response = self.client.post(url, values, follow=True)
        self.assertContains(response, "7 pcs masuk")
        sale.refresh_from_db()
        self.assertEqual(sale.allocated_cost, 123066)
        self.assertEqual(FIFOLayer.objects.get().remaining_qty, 5)
        self.assertEqual(HistoricalReceipt.objects.get().retail_price_snapshot, 200000)
        self.assertTrue(AuditEvent.objects.filter(action="historical_inbound_approved").exists())
        actual = live_incoming_actuals(date(2026, 8, 1))[self.sku.id]
        self.assertEqual(actual, {"incoming_qty":7,"incoming_cogs":430731,"incoming_gross":1400000})
        self.assertEqual(report_cost_actuals(2026, 12, [self.sku.id])[0][self.sku.pk,8],actual)
        self.assertContains(self.client.get(reverse("inventory:inbound")), "GRN-A")
        wb = load_workbook(BytesIO(self.client.get(reverse("inventory:inbound"), {"export":"xlsx"}).content))
        self.assertEqual(wb["Inbound History"]["I2"].value, 7)
        self.client.post(url, values)
        other = stage(file([*self.row[:4], 8, 98]), 1000, self.user)
        self.assertTrue(review(other)[0]["blocked"])
        self.assertEqual(HistoricalReceipt.objects.count(), 1)

    def test_stale_price_and_invalid_submission(self, _):
        token = review(self.batch)[0]["token"]
        for tokens, evidence, confirm in [([token], "", True),([token], "test", False),
                                          ([token,token],"test",True),([token+"bad"],"test",True)]:
            with self.assertRaises(ValidationError):
                approve(self.batch.pk,tokens,self.user,evidence,confirm)
        self.line.retail_price_snapshot = 250000
        self.line.save()
        with self.assertRaises(ValidationError):
            approve(self.batch.pk,[token],self.user,"GRN",True)
        self.assertFalse(HistoricalReceipt.objects.exists())

    def test_permissions(self, _):
        self.user.module_access = {"operation":"edit"}
        self.user.save()
        with self.assertRaises(PermissionDenied):
            approve(self.batch.pk,[],self.user,"GRN",True)
        self.assertEqual(self.client.post(reverse("inventory:historical_approve",args=[self.batch.pk])).status_code,403)
        self.user.module_access = {"operation":"view"}
        self.user.save()
        with self.assertRaises(PermissionDenied):
            stage(file(self.row), 1000, self.user)
        self.user.module_access = {"operation":"approve"}
        self.user.tab_access = {"operation":["inventory"]}
        self.user.save()
        self.assertEqual(self.client.get(reverse("inventory:historical")).status_code,403)

    def test_open_po_and_later_month_close(self, _):
        token = review(self.batch)[0]["token"]
        self.po.status = PurchaseOrder.Status.RELEASED
        self.po.save()
        self.assertIn("PO", str(review(self.batch)[0]["blocked"]))
        self.po.status = PurchaseOrder.Status.CANCELLED
        self.po.save()
        IncomingMonthClose.objects.create(month=date(2026,9,1),cutoff_date=date(2026,9,30),closed_by=self.user,evidence_reference="A")
        with self.assertRaises(ValidationError):
            approve(self.batch.pk,[token],self.user,"GRN",True)
        self.assertFalse(HistoricalReceipt.objects.exists())

    def test_repeated_rows_need_separate_verification(self, _):
        batch = stage(file(self.row, self.row), 1000, self.user)
        r = review(batch)[0]
        self.assertEqual(r["qty"],14)
        self.assertTrue(r["warnings"])
        with self.assertRaises(ValidationError):
            approve(batch.pk,[r["token"]],self.user,"GRN",True)
        approve(batch.pk,[r["token"]],self.user,"GRN",True,True)
        self.assertEqual(HistoricalReceipt.objects.get().source_rows,[2,3])

    def test_invalid_file_period_size_quantity_price(self, _):
        for price in [0,-4,None,"=1+2"]:
            with self.assertRaises(ValidationError):
                stage(file([*self.row[:-1],price]), 1000,self.user)
        for quantity in [-1,1.2,0]:
            with self.assertRaises(ValidationError):
                stage(file([*self.row[:4],quantity,98]), 1000,self.user)
        for index, value in [(0,date(2026,7,31)),(0,date(2027,1,1)),(1,"KO"),(3,"XL")]:
            row = self.row.copy()
            row[index] = value
            self.assertTrue(review(stage(file(row),1000,self.user))[0]["blocked"])
        self.assertTrue(review(stage(file(self.row),1,self.user))[0]["blocked"])
        self.line.is_counted = False
        self.line.save()
        self.assertEqual(review(self.batch)[0]["price_source"], "Bank Data")
        self.sku.current_retail_price = None
        self.sku.save()
        self.assertTrue(review(self.batch)[0]["blocked"])

    def test_rollback(self, _):
        post_sales_out(self.line,self.user)
        with patch("inventory.services.historical.rebuild_fifo_for_sku",side_effect=ValidationError("Error")):
            with self.assertRaises(ValidationError):
                approve(self.batch.pk,[review(self.batch)[0]["token"]],self.user,"GRN",True)
        self.assertFalse(HistoricalReceipt.objects.exists())
        self.assertFalse(FIFOLayer.objects.exists())
        self.assertFalse(InventoryMovement.objects.filter(direction="IN").exists())

    def test_matching_dates_separate_sizes_and_mixed_receipts(self, _):
        from .services.fifo import record_inbound
        from .services.reporting import inventory_summary_rows
        from master_data.models import SKU

        other = SKU.objects.create(sku="SKU-2", size="XL", product_variant=self.sku.product_variant)
        second = [self.row[0], other.sku, "Product", "XL", 1, 98]
        mixed = stage(file(self.row, second), 1000, self.user)
        first, missing = review(mixed)
        self.assertEqual(first["qty"], 7)
        self.assertFalse(missing["blocked"])
        self.assertEqual(missing["price_source"], "Sales artikel")
        self.assertEqual(missing["retail"], first["retail"])
        self.assertTrue(missing["warnings"])
        self.po.status = PurchaseOrder.Status.RELEASED
        self.po.save()
        self.po_line.qc_passed_before_cutover_qty = 10
        self.po_line.save()
        record_inbound(po_line=self.po_line, inbound_date=date(2026,8,1), received_qty=10,
                       actor=self.user, warehouse=self.warehouse, reference="NORMAL")
        current = review(mixed)[0]
        self.assertTrue(current["warnings"])
        approve(mixed.pk,[current["token"]],self.user,"HISTORY",True,True)
        self.assertEqual(inventory_summary_rows([self.sku],warehouse=self.warehouse)[0]["balance"],17)
        monthly = report_cost_actuals(2026,12,[self.sku.pk])[0][self.sku.pk,8]
        self.assertEqual(monthly["incoming_qty"],17)
        self.assertEqual(monthly["incoming_cogs"],1630731)
        self.assertEqual(monthly["incoming_gross"],3400000)

    def test_user_cannot_post_hidden_or_blocked_entries(self, _):
        batch = stage(file([*self.row[:1],"UNKNOWN",*self.row[2:]],self.row),1000,self.user)
        with self.assertRaises(ValidationError):
            approve(batch.pk,[r["token"] for r in review(batch)],self.user,"EVIDENCE",True,True)
        self.assertFalse(InventoryMovement.objects.exists())

    def test_bank_fallback_review_and_audit(self, _):
        self.line.current_status = "Retur"
        self.line.save()
        row = review(self.batch)[0]
        self.assertIsNone(row["priced"])
        self.assertEqual(row["price_source"], "Bank Data")
        with self.assertRaises(ValidationError):
            approve(self.batch.pk, [row["token"]], self.user, "DOC", True)
        self.sku.current_retail_price = 249000
        self.sku.save()
        with self.assertRaises(ValidationError):
            approve(self.batch.pk, [row["token"]], self.user, "DOC", True, True)
        token = review(self.batch)[0]["token"]
        approve(self.batch.pk, [token], self.user, "DOC", True, True)
        self.assertEqual(HistoricalReceipt.objects.get().retail_price_snapshot, 249000)
        audit = AuditEvent.objects.get(action="historical_inbound_approved").after_values
        self.assertEqual(audit["retail_source"], "Bank Data")
        self.assertIsNone(audit["sales_date"])
        self.assertEqual(review(self.batch)[0]["price_source"], "Saat disetujui")

    def test_article_disagrees_with_master(self, _):
        from master_data.models import SKU
        other = SKU.objects.create(sku="SKU-2", size="XL", product_variant=self.sku.product_variant,
                                   current_retail_price=249000)
        batch = stage(file([self.row[0], other.sku, "Product", "XL", 1, 98]), 1000, self.user)
        row = review(batch)[0]
        self.assertEqual(row["price_source"], "Bank Data")
        self.assertEqual(row["retail"], 249000)
        self.assertIn("berbeda", str(row["warnings"]))
        self.assertEqual(review(self.batch)[0]["price_source"], "Sales SKU")

    def test_distinct_receipt_never_consumes_open_po(self, _):
        self.po.status = PurchaseOrder.Status.RELEASED
        self.po.save()
        with patch("inventory.services.historical._REVIEWED_FILE", self.batch.digest), \
             patch("inventory.services.historical._DISTINCT_PO", {self.po.po_number: {2}}):
            row = review(self.batch)[0]
            self.assertEqual(row["separate"], self.po.po_number)
            self.assertFalse(row["blocked"])
            self.assertTrue(row["warnings"])
            self.assertContains(self.client.get(reverse("inventory:historical_detail", args=[self.batch.pk])),
                                'data-distinct="1"')
            with self.assertRaises(ValidationError):
                approve(self.batch.pk, [row["token"]], self.user, "DOC", True, True)
            self.assertFalse(InventoryMovement.objects.exists())
            copy = stage(file([*self.row[:4], 9, 98]), 1000, self.user)
            self.assertTrue(review(copy)[0]["blocked"])
            with self.assertRaises(ValidationError):
                approve(copy.pk, [review(copy)[0]["token"]], self.user, "DOC", True, True, distinct=True)
            self.assertEqual(approve(self.batch.pk, [row["token"]], self.user, "DOC",
                                     True, True, distinct=True), 7)
            self.assertFalse(self.po_line.inbound_receipts.exists())
            self.po_line.refresh_from_db()
            self.assertEqual(self.po_line.ordered_qty, 10)
            self.assertEqual(AuditEvent.objects.get(action="historical_inbound_approved")
                             .after_values["separate_from"], self.po.po_number)
            with self.assertRaises(ValidationError):
                approve(self.batch.pk, [row["token"]], self.user, "DOC", True, True, distinct=True)
            self.assertEqual(InventoryMovement.objects.count(), 1)

    def test_same_day_delivery_requires_exact_later_receipt(self, _):
        from production.models import ProductionActivity, ProductionDeliveryOrder
        from .models import InboundReceipt
        delivery = ProductionDeliveryOrder.objects.create(
            number="DOP.VOB-11/26-035", issue_month=date(2026,11,1), sequence=35,
            delivery_date=self.row[0], production_order=self.production_order, created_by=self.user)
        act = ProductionActivity.objects.create(
            production_order=self.production_order, po_line=self.po_line, delivery_order=delivery,
            entry_kind="ACTIVITY", activity_type="WAREHOUSE_DELIVERY", activity_date=self.row[0], quantity=250)
        with patch("inventory.services.historical._REVIEWED_FILE", self.batch.digest), \
             patch("inventory.services.historical._LATER_DELIVERY", {2: 250}):
            self.assertTrue(review(self.batch)[0]["blocked"])
            receipt = InboundReceipt.objects.create(po_line=self.po_line, delivery_activity=act, received_qty=250,
                inbound_date=date(2026,12,24), reference="DOP", warehouse=self.warehouse, recorded_by=self.user)
            row = review(self.batch)[0]
            self.assertFalse(row["blocked"])
            self.assertIn(delivery.number, row["separate"])
            receipt.received_qty = 249
            receipt.save()
            with self.assertRaises(ValidationError):
                approve(self.batch.pk, [row["token"]], self.user, "DOC", True, True, distinct=True)
            self.assertTrue(review(self.batch)[0]["blocked"])
