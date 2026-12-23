import csv
import hashlib
import io
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from inventory.models import FIFOOpeningImportBatch, InventoryMovement
from master_data.models import Category, Product, ProductStatus, ProductVariant, SKU
from sales.models import SalesOrder, SalesOrderLine
from sales.services.manual import create_manual_sale
from sales.services.requirements import import_requirements, summarize_import_requirements

from .models import RawFile, SalesImportBatch, StagedSalesRow
from .services.website_sales import WEBSITE_TEMPLATE_HEADERS


@override_settings(SALES_IMPORT_COMMIT_ENABLED=True)
class WebsiteSalesImportTests(TestCase):
    def setUp(self):
        storage = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(PRIVATE_UPLOAD_ROOT=Path(storage)))
        self.actor = get_user_model().objects.create_superuser(username="website-admin")
        self.client.force_login(self.actor)
        self.order_time = timezone.make_aware(datetime(2026, 8, 22, 10))
        status = ProductStatus.objects.create(code="ACTIVE", name="Regular")
        category = Category.objects.create(code="SHIRT", name="Shirt")
        product = Product.objects.create(code="P-1", name="Shirt", status=status, category=category)
        variant = ProductVariant.objects.create(product=product, name="Black")
        self.sku = SKU.objects.create(
            sku="VOB-W1.L", product_variant=variant,
            current_retail_price="250000", current_master_cogs="100000",
        )
        raw = RawFile.objects.create(
            dataset_type=RawFile.DatasetType.FIFO_OPENING,
            original_filename="opening.xlsx", storage_path="opening.xlsx",
            checksum_sha256=hashlib.sha256(b"opening").hexdigest(), byte_size=7,
            detected_format="xlsx", uploaded_by=self.actor,
        )
        FIFOOpeningImportBatch.objects.create(raw_file=raw, status=FIFOOpeningImportBatch.Status.COMMITTED)
        self.upload_url = reverse("imports:sales_upload")

    def _row(self, identifier, *, source="vobia.id", status="Paid", sku=None):
        return (
            f"WEB-{identifier}", status, sku or self.sku.sku, 2, 195000,
            self.order_time.isoformat(), "", f"INV-{identifier}", f"SO-{identifier}",
            source, "",
        )

    def _post(self, rows, headers=WEBSITE_TEMPLATE_HEADERS):
        text = io.StringIO(newline="")
        writer = csv.writer(text)
        writer.writerow(headers)
        writer.writerows(rows)
        uploaded_file = SimpleUploadedFile("website.csv", text.getvalue().encode(), content_type="text/csv")
        return self.client.post(self.upload_url, {"source": "Website", "file": uploaded_file})

    def _manual(self, number, source="Website"):
        return create_manual_sale(
            source_label=source, order_number=number, order_datetime=self.order_time,
            sku=self.sku, quantity=3, net_unit_price=Decimal("210000"), status="Pending",
            actor=self.actor,
        )

    def test_website_file_previews_only_website_and_skips_manual_at_commit(self):
        manual = self._manual("#inv-1")
        offline = self._manual("WEB-2", source="Offline")
        response = self._post([
            self._row(1), self._row(2), self._row(3, source="Shopee"),
            self._row(4, status="Pending"),
        ])
        batch = SalesImportBatch.objects.get(source="Website")
        self.assertRedirects(response, reverse("imports:sales_detail", args=[batch.pk]))
        self.assertEqual(SalesOrder.objects.count(), 2)
        staged = {row.order_number: row for row in batch.staged_rows.all()}
        self.assertEqual(set(staged), {"#inv-1", "WEB-2", "WEB-4"})
        self.assertEqual(staged["#inv-1"].proposed_action, StagedSalesRow.ProposedAction.EXISTING_MANUAL)
        self.assertEqual(staged["WEB-4"].proposed_action, StagedSalesRow.ProposedAction.UNPAID)
        self.assertEqual(batch.quality_summary["website_outside_source_rows"], 1)
        self.assertContains(self.client.get(response.url), "Sudah diinput manual")
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))
        batch.refresh_from_db()
        self.assertEqual(batch.status, SalesImportBatch.Status.COMMITTED)
        self.assertEqual(SalesOrder.objects.count(), 3)
        line = SalesOrderLine.objects.get(order__source_label="Website", order__order_number="WEB-2")
        self.assertEqual(line.total_net_sales, Decimal("390000"))
        self.assertEqual(line.order.source, SalesOrder.Source.OTHER)
        self.assertFalse(InventoryMovement.objects.filter(sales_line=line).exists())
        manual.refresh_from_db()
        offline.refresh_from_db()
        self.assertEqual(manual.quantity, 3)
        self.assertEqual(offline.quantity, 3)

    def test_manual_addition_between_preview_and_commit_is_skipped(self):
        self._post([self._row(2)])
        batch = SalesImportBatch.objects.get()
        manual = self._manual("SO-2")
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))
        self.assertEqual(SalesOrder.objects.get().pk, manual.order_id)
        self.assertEqual(SalesOrderLine.objects.get().pk, manual.pk)

    def test_reimport_of_website_order_does_not_duplicate_order(self):
        self._post([self._row(2)])
        batch = SalesImportBatch.objects.get()
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))
        duplicate = self._post([self._row(2)])
        self.assertContains(duplicate, "File identik sudah pernah diunggah")
        # An updated export can use the invoice instead of the storefront order number.
        row = self._row(2, source="Website")
        self._post([("INV-2", *row[1:])])
        second_batch = SalesImportBatch.objects.exclude(id=batch.pk).get()
        self.assertEqual(second_batch.staged_rows.get().order_number, "WEB-2")
        self.client.post(reverse("imports:sales_approve", args=[second_batch.pk]))
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_missing_sku_blocks_commit(self):
        self._post([self._row(2, sku="BELUM-ADA")])
        batch = SalesImportBatch.objects.get()
        self.assertEqual(batch.status, SalesImportBatch.Status.BLOCKED)
        self.assertTrue(batch.issues.filter(code="UNKNOWN_SKU", is_blocking=True).exists())
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))
        self.assertFalse(SalesOrder.objects.exists())

    def test_website_excel_template_uploads_through_normal_import(self):
        response = self.client.get(reverse("imports:sales_website_template"))
        workbook = load_workbook(io.BytesIO(response.content))
        self.assertEqual(tuple(cell.value for cell in workbook.active[1]), WEBSITE_TEMPLATE_HEADERS)
        workbook.active.append(self._row(21))
        # Excel can store a numeric order number as a number rather than text.
        workbook.active["A2"] = 8921013
        output = io.BytesIO()
        workbook.save(output)
        workbook.close()
        uploaded_file = SimpleUploadedFile("website.xlsx", output.getvalue())
        self.client.post(self.upload_url, {"source": "Website", "file": uploaded_file})
        row = SalesImportBatch.objects.get().staged_rows.get()
        self.assertEqual(row.order_number, "8921013")
        self.assertEqual(row.proposed_action, StagedSalesRow.ProposedAction.NEW)

    def test_jubelio_order_summary_is_rejected_with_helpful_missing_detail_message(self):
        headers = ("Nomor", "Tgl.Pesanan", "Pelanggan", "Lokasi", "Nilai", "Nama Toko")
        self._post([("WB-23", "23/12/2026", "", "Pusat", 489000, "Vobia")], headers=headers)
        batch = SalesImportBatch.objects.get()
        self.assertEqual(batch.status, SalesImportBatch.Status.BLOCKED)
        self.assertIn("ringkasan order", batch.issues.get().message)

    def test_website_upload_route_selected_instead_of_old_api_form(self):
        redirect_url = f"{self.upload_url}?source=Website"
        response = self.client.get(reverse("imports:sales_website_upload_redirect"))
        self.assertRedirects(response, redirect_url)
        self.assertContains(self.client.get(redirect_url), '<option value="Website" selected>Website</option>', html=True)

    def test_native_jubelio_order_report_keeps_vobia_only_and_uses_line_amount(self):
        headers = (
            "SKU", "Nama Barang", "Merk", "Merk Lainnya", "No Pesanan", "No Invoice",
            "Lokasi", "Sumber", "Tanggal", "Pelanggan", "No Telp", "QTY", "amount",
            "Nama Toko", "Status", "Catatan",
        )
        def report_row(number, source, shop, status, invoice=""):
            return (
                self.sku.sku, "", "", "", number, invoice, "Pusat", source,
                self.order_time.isoformat(), "", "", 2, 395000, shop, status, "",
            )
        response = self._post([
            report_row("WB-1", "JUBELIO STORE", "Vobia", "PAID"),
            report_row("WB-2", "JUBELIO STORE", "Vobia", "PROCESSING", "INV-2"),
            report_row("WB-3", "JUBELIO STORE", "Vobia", "SHIPPED", "INV-3"),
            report_row("OTHER-1", "SHOPEE", "Vobia", "PAID"),
            report_row("OTHER-2", "JUBELIO STORE", "Toko Lain", "PAID"),
        ], headers)
        batch = SalesImportBatch.objects.get()
        self.assertRedirects(response, reverse("imports:sales_detail", args=[batch.pk]))
        self.assertEqual(batch.status, SalesImportBatch.Status.READY)
        self.assertEqual(batch.quality_summary["website_outside_source_rows"], 2)
        self.assertEqual(set(batch.staged_rows.values_list("order_number", flat=True)), {"WB-1", "WB-2", "WB-3"})
        self.assertEqual(batch.staged_rows.get(order_number="WB-1").net_unit_price, Decimal("197500"))
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))
        self.assertEqual(SalesOrder.objects.count(), 3)
        self.assertTrue(InventoryMovement.objects.filter(sales_line__order__order_number="WB-3").exists())
        self.assertFalse(InventoryMovement.objects.filter(sales_line__order__order_number="WB-2").exists())

    def test_requirements_include_current_website_statuses_in_both_tables(self):
        self._manual("MANUAL-WEBSITE")
        self._manual("MANUAL-OFFLINE", source="Offline")
        self._post([self._row(2), self._row(3, status="Pending")])
        batch = SalesImportBatch.objects.get()
        self.client.post(reverse("imports:sales_approve", args=[batch.pk]))

        today = self.order_time.date()
        detail = import_requirements(as_of_date=today)
        website = next(row for row in detail if row["source"] == "Website")
        self.assertEqual(website["period_start"], today)
        self.assertEqual(website["period_end"], today)
        self.assertEqual(website["nonfinal_count"], 2)
        self.assertEqual(website["nonfinal_statuses"], "Paid, Pending")
        self.assertEqual(website["reason"], "Status pesanan belum final")
        self.assertEqual(website["last_cutoff"], today)
        self.assertIn(
            {"source": "Website", "period_start": today, "period_end": today},
            summarize_import_requirements(detail, as_of_date=today),
        )
        with patch("django.utils.timezone.localdate", return_value=today):
            page = self.client.get(reverse("imports:sales_list"))
        self.assertEqual(next(row for row in page.context["requirements"] if row["source"] == "Website"), website)
        self.assertContains(page, "<strong>Website</strong>", count=3, html=True)

    def test_website_requirements_clear_after_latest_status_update(self):
        self._post([self._row(2), self._row(3, status="Pending"), self._row(4, status="Pending")])
        first = SalesImportBatch.objects.get()
        self.client.post(reverse("imports:sales_approve", args=[first.pk]))
        self._post([self._row(2, status="Completed"), self._row(3, status="Completed"), self._row(4, status="Cancelled")])
        second = SalesImportBatch.objects.exclude(pk=first.pk).get()
        self.client.post(reverse("imports:sales_approve", args=[second.pk]))
        second.refresh_from_db()
        self.assertEqual(second.status, SalesImportBatch.Status.COMMITTED)

        tomorrow = self.order_time.date() + timedelta(days=1)
        requirements = import_requirements(as_of_date=tomorrow)
        self.assertFalse(any(row["source"] == "Website" for row in requirements))
        self.assertEqual(SalesOrder.objects.filter(source_label="Website", current_status="Selesai").count(), 2)
