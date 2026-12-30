from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from audit.models import AuditEvent
from master_data.models import Category, Product, ProductStatus, ProductVariant, SKU
from sales.models import SalesOrder, SalesOrderLine

from .models import IncomingPlan, ProjectionScenario, SalesProjection
from .services.workflows import approve_scenario, save_scenario_draft


class ClosedSalesTests(TestCase):
    def setUp(self):
        self.today = self.enterContext(patch("django.utils.timezone.localdate", return_value=date(2027, 1, 1)))
        self.user = User.objects.create_superuser(username="planner")
        self.client.force_login(self.user)
        product = Product.objects.create(
            code="CLOSED", name="Knitwear Test", parent_sku="KNIT",
            status=ProductStatus.objects.create(code="CLOSED", name="Active"),
            category=Category.objects.create(code="CLOSED", name="Apparel"),
        )
        self.variant = ProductVariant.objects.create(product=product, name="Black")
        self.sku = SKU.objects.create(sku="TEST-A", product_variant=self.variant)
        self.scenario = ProjectionScenario.objects.create(
            name="Year boundary", start_month=date(2026, 12, 1), end_month=date(2026, 12, 1),
            created_by=self.user,
        )
        self.old = self.plan(self.sku, date(2026, 12, 1), 32)
        self.url = reverse("merchandising:update_scenario_draft", args=[self.scenario.pk])

    def plan(self, sku, month, qty):
        return SalesProjection.objects.create(
            scenario=self.scenario, sku=sku, month=month,
            system_recommendation=qty - 1, adit_adjustment=1, retail_price_snapshot=100,
        )

    def sell(self, day, qty, counted=True, sku=None):
        stamp = datetime.combine(day, datetime.min.time())
        order = SalesOrder.objects.create(
            order_number=str(uuid4()), order_date=day, order_datetime=timezone.make_aware(stamp),
            source=SalesOrder.Source.OTHER, source_label="Test",
            current_status="Selesai", source_status="Selesai",
            first_seen_batch_id=uuid4(), latest_batch_id=uuid4(),
        )
        return SalesOrderLine.objects.create(
            order=order, sku=sku or self.sku, sku_code_snapshot=(sku or self.sku).sku,
            quantity=qty, net_unit_price=90, total_net_sales=qty * 90, is_counted=counted,
        )

    def matrix(self):
        page = self.client.get(reverse("merchandising:planning_builder"), {"view_draft": self.scenario.pk})
        self.assertEqual(page.status_code, 200)
        return page

    @staticmethod
    def cell(cells, month, metric="sales"):
        return next(cell for cell in cells if cell["month_key"] == month and cell["metric"] == metric)

    def test_calendar_switch_and_new_import_without_overwriting_forecast(self):
        self.sell(date(2026, 12, 1), 3)
        self.sell(date(2026, 12, 31), 4)
        self.sell(date(2026, 12, 15), 100, counted=False)
        self.sell(date(2027, 1, 1), 60)
        self.today.return_value = date(2026, 12, 31)
        before = self.matrix()
        self.assertContains(before, f'name="sales_qty_{self.old.pk}"')
        self.assertEqual(self.cell(before.context["draft_matrix_summary"]["cells"], "2026-12")["value"], 32)
        self.today.return_value = date(2027, 1, 1)
        page = self.matrix()
        self.assertContains(page, "Sales Aktual QTY")
        self.assertContains(page, "disabled data-sales-actual")
        self.assertNotContains(page, f'name="sales_qty_{self.old.pk}"')
        self.assertEqual(self.cell(page.context["draft_matrix_summary"]["cells"], "2026-12")["value"], 7)
        self.sell(date(2026, 12, 18), 1)
        self.assertEqual(self.cell(self.matrix().context["draft_matrix_summary"]["cells"], "2026-12")["value"], 8)
        self.old.refresh_from_db()
        self.assertEqual(self.old.proposed_qty, 32)
        self.assertIsNone(self.old.final_approved_qty)

    def test_mixed_revision_parent_growth_ending_and_current_baseline(self):
        self.scenario.status = ProjectionScenario.Status.REVISION_DRAFT
        self.scenario.end_month = date(2027, 2, 1)
        self.scenario.save()
        other = SKU.objects.create(sku="TEST-B", product_variant=self.variant)
        self.plan(other, date(2026, 12, 1), 43)
        jan = self.plan(self.sku, date(2027, 1, 1), 12)
        feb = self.plan(self.sku, date(2027, 2, 1), 14)
        self.sell(date(2026, 11, 30), 5)
        self.sell(date(2026, 12, 7), 7)
        self.sell(date(2026, 12, 12), 3, sku=other)
        self.sell(date(2027, 1, 1), 51)
        IncomingPlan.objects.create(
            scenario=self.scenario, sales_projection=self.old, sku=self.sku, month=self.old.month,
            prior_ending_qty=0, minimum_incoming=0, recommended_incoming=18,
        )
        page = self.matrix()
        self.assertContains(page, f'name="sales_qty_{jan.pk}"')
        self.assertContains(page, f'name="sales_qty_{feb.pk}"')
        self.assertContains(page, "Sales Projection QTY")
        sku = next(r for r in page.context["draft_sku_matrix_rows"] if r["identity"] == self.sku.sku)
        self.assertEqual(self.cell(sku["cells"], "2026-12", "ending")["value"], 11)
        self.assertEqual(self.cell(sku["cells"], "2026-12", "stock_ratio")["value"], Decimal(18) / 7)
        for cells in (page.context["draft_matrix_summary"]["cells"],
                      page.context["draft_parent_matrix_rows"][0]["cells"]):
            self.assertEqual(self.cell(cells, "2026-12")["value"], 10)
            self.assertEqual(self.cell(cells, "2026-12")["growth_pct"], 100)
            self.assertEqual(self.cell(cells, "2027-01", "baseline")["value"], 7)
            self.assertEqual(self.cell(cells, "2027-01")["value"], 12)
            self.assertEqual(self.cell(cells, "2027-02")["value"], 14)
        save_scenario_draft(self.scenario.pk, self.user, sales_values={str(jan.pk): "15"})
        jan.refresh_from_db()
        self.assertEqual(jan.proposed_qty, 15)
        self.old.refresh_from_db()
        self.assertEqual(self.old.proposed_qty, 32)

    def test_no_counted_sales_is_zero_even_for_approved_forecast(self):
        self.sell(date(2026, 12, 10), 20, counted=False)
        self.scenario.status = ProjectionScenario.Status.APPROVED
        self.scenario.save()
        self.old.approval_status = SalesProjection.ApprovalStatus.APPROVED
        self.old.final_approved_qty = 32
        self.old.save()
        page = self.matrix()
        self.assertEqual(self.cell(page.context["draft_matrix_summary"]["cells"], "2026-12")["value"], 0)
        self.old.refresh_from_db()
        self.assertEqual(self.old.final_approved_qty, 32)

    def test_stale_form_and_individual_approval_cannot_override_actuals(self):
        self.sell(date(2026, 12, 10), 7)
        for action in ("save", "approve"):
            response = self.client.post(self.url, {"action": action, f"sales_qty_{self.old.pk}": "99"}, follow=True)
            self.assertContains(response, "Sales aktual tidak dapat diedit")
        self.client.post(reverse("merchandising:approve_projection", args=[self.old.pk]), {"final_qty": "99"})
        self.old.refresh_from_db()
        self.assertEqual(self.old.proposed_qty, 32)
        self.assertIsNone(self.old.final_approved_qty)
        self.assertFalse(IncomingPlan.objects.filter(scenario=self.scenario).exists())

    def test_minimum_and_new_approval_use_actual_but_retain_original(self):
        self.sell(date(2026, 12, 10), 7)
        incoming = {str(self.old.pk): "6"}
        save_scenario_draft(self.scenario.pk, self.user, incoming_values=incoming)
        plan = IncomingPlan.objects.get(scenario=self.scenario)
        self.assertEqual(plan.minimum_incoming, 7)
        with self.assertRaisesMessage(ValidationError, "minimum 7"):
            approve_scenario(self.scenario.pk, self.user)
        approve_scenario(self.scenario.pk, self.user, incoming_values={str(self.old.pk): "8"})
        self.old.refresh_from_db()
        self.assertEqual(self.old.proposed_qty, 32)
        self.assertEqual(self.old.final_approved_qty, 7)
        event = AuditEvent.objects.get(action="sales_projection_approved", entity_id=str(self.old.pk))
        self.assertEqual(event.after_values["quantity_source"], "actual")

    def test_mixed_approval_validates_closed_rows_without_form_inputs(self):
        self.scenario.end_month = date(2027, 1, 1)
        self.scenario.save()
        jan = self.plan(self.sku, date(2027, 1, 1), 12)
        status = self.variant.product.status
        status.name = "Discontinue"
        status.save()
        # Both inputs are disabled in December. January still sends Sales.
        approve_scenario(self.scenario.pk, self.user, sales_values={str(jan.pk): "0"})
        self.old.refresh_from_db()
        self.assertEqual(self.old.final_approved_qty, 0)
        self.assertEqual(self.old.proposed_qty, 32)
        self.assertEqual(IncomingPlan.objects.get(sales_projection=self.old).final_approved_incoming, 0)

    def test_money_columns_use_actual_units_and_keep_estimate_labels(self):
        self.sell(date(2026, 12, 5), 7)
        page = self.client.get(reverse("merchandising:planning_builder"), {
            "view_draft": self.scenario.pk, "draft_month": "2026-12",
            "draft_metric": "sales", "draft_submetric": ["gross", "net"],
        })
        self.assertContains(page, "Estimasi Gross dari Qty Aktual")
        self.assertContains(page, "Estimasi Net dari Qty Aktual")
        sales_cells = [c for c in page.context["draft_matrix_summary"]["cells"] if c["metric"] == "sales"]
        self.assertEqual([c["value"] for c in sales_cells], [700, 679])
