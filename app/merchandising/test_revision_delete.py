from datetime import date
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from audit.models import AuditEvent
from inventory.models import InboundReceipt
from master_data.models import Category, Product, ProductStatus, ProductVariant, SKU, Supplier, Warehouse
from purchasing.models import PPICRequirement, PurchaseOrder, PurchaseOrderLine

from .models import IncomingPlan, ProjectionScenario, SalesProjection
from .services.workflows import approve_scenario, delete_draft_scenario, open_scenario_revision


class RevisionDeleteTests(TestCase):
    def setUp(self):
        self.month = date(2026, 9, 1)
        self.enterContext(patch("django.utils.timezone.localdate", return_value=self.month))
        self.actor = User.objects.create_user(username="planner", module_access={"operation": "approve"})
        self.client.force_login(self.actor)
        self.list_url = reverse("merchandising:planning_builder")
        self.scenario = ProjectionScenario.objects.create(
            name="Test Sep - October", created_by=self.actor, start_month=self.month, end_month=self.month,
        )
        self.url = reverse("merchandising:delete_scenario", args=[self.scenario.pk])
        self.confirm = {"expected_status": "REVISION_DRAFT", "confirm_ppic": "1"}
        product = Product.objects.create(
            code="TEST", name="Test",
            category=Category.objects.create(code="TEST", name="Test"),
            status=ProductStatus.objects.create(code="ACTIVE", name="Active"),
        )
        variant = ProductVariant.objects.create(product=product, name="Blue")
        self.sku = SKU.objects.create(sku="TEST1", product_variant=variant)
        self.projection = SalesProjection.objects.create(
            scenario=self.scenario, month=self.month, sku=self.sku, system_recommendation=10,
        )

    def revise(self, qty=12, with_po=False):
        approve_scenario(
            self.scenario.pk, self.actor,
            sales_values={str(self.projection.pk): str(min(10, qty))},
            incoming_values={str(self.projection.pk): str(qty)},
        )
        self.plan = IncomingPlan.objects.get(scenario=self.scenario)
        if qty:
            self.req = PPICRequirement.objects.get(incoming_plan=self.plan)
        if with_po:
            self.line = self.create_line(self.req)
        open_scenario_revision(self.scenario.pk, self.actor, "Test revision")

    def create_line(self, requirement):
        supplier, _ = Supplier.objects.get_or_create(code="T", defaults={"name": "Test"})
        order = PurchaseOrder.objects.create(
            supplier=supplier, need_month=self.month, created_by=self.actor,
            status=PurchaseOrder.Status.RELEASED,
        )
        return PurchaseOrderLine.objects.create(
            po=order, sku=self.sku, requirement=requirement, ordered_qty=12,
        )

    def receive(self, line):
        return InboundReceipt.objects.create(
            po_line=line, received_qty=1, reference="Partial",
            inbound_date=date(2026, 10, 1), recorded_by=self.actor,
            warehouse=Warehouse.objects.create(code="WH", name="Test"),
        )

    def test_revision_only_and_unrelated_sku_receipt(self):
        self.revise(qty=0)
        receipt = self.receive(self.create_line(None))
        self.assertContains(self.client.get(self.list_url), f'action="{self.url}"')
        self.assertRedirects(self.client.post(self.url, self.confirm), self.list_url)
        self.assertFalse(ProjectionScenario.objects.filter(pk=self.scenario.pk).exists())
        self.assertFalse(SalesProjection.objects.filter(pk=self.projection.pk).exists())
        self.assertFalse(IncomingPlan.objects.filter(pk=self.plan.pk).exists())
        receipt.refresh_from_db()
        self.assertTrue(AuditEvent.objects.filter(action="projection_scenario_revision_opened").exists())
        audit = AuditEvent.objects.get(action="projection_scenario_revision_deleted")
        self.assertEqual(audit.before_values["status"], "REVISION_DRAFT")
        self.assertEqual(audit.actor, self.actor)

    def test_ppic_and_order_survive_without_receipts(self):
        self.revise(with_po=True)
        page = self.client.get(self.list_url)
        self.assertContains(page, "Kebutuhan PPIC tetap berlaku")
        self.assertContains(page, 'name="confirm_ppic" value="1"')
        self.assertContains(page, f'action="{self.url}"')
        self.client.post(self.url, self.confirm)
        self.assertFalse(ProjectionScenario.objects.filter(pk=self.scenario.pk).exists())
        self.req.refresh_from_db()
        self.line.refresh_from_db()
        self.assertIsNone(self.req.incoming_plan_id)
        self.assertEqual(self.req.approved_qty, 12)
        self.assertEqual(self.req.revisions.count(), 1)
        self.assertEqual(self.line.requirement_id, self.req.pk)
        self.assertEqual(self.line.ordered_qty, 12)
        self.assertEqual(self.line.po.status, PurchaseOrder.Status.RELEASED)
        audit = AuditEvent.objects.get(action="projection_scenario_revision_deleted")
        self.assertEqual(audit.before_values["ppic_links"][str(self.req.pk)], str(self.plan.pk))
        self.assertEqual(audit.before_values["po_lines"], [str(self.line.pk)])

    def test_partial_receipt_after_page_load_blocks_entire_delete(self):
        self.revise(with_po=True)
        self.assertContains(self.client.get(self.list_url), f'action="{self.url}"')
        receipt = self.receive(self.line)
        page = self.client.get(self.list_url)
        self.assertNotContains(page, f'action="{self.url}"')
        self.assertContains(page, "Sudah ada inbound terkait")
        self.assertContains(self.client.post(self.url, self.confirm, follow=True), "sudah ada inbound terkait")
        self.req.refresh_from_db()
        self.assertEqual(self.req.incoming_plan_id, self.plan.pk)
        self.scenario.refresh_from_db()
        self.projection.refresh_from_db()
        receipt.refresh_from_db()
        self.assertFalse(AuditEvent.objects.filter(action="projection_scenario_revision_deleted").exists())

    def test_legacy_receipt_on_cancelled_po_also_blocks(self):
        self.revise(with_po=True)
        PurchaseOrderLine.objects.filter(pk=self.line.pk).update(received_before_cutover_qty=1, qc_passed_before_cutover_qty=1)
        PurchaseOrder.objects.filter(pk=self.line.po_id).update(status="CANCELLED")
        with self.assertRaisesMessage(ValidationError, "inbound"):
            delete_draft_scenario(self.scenario.pk, self.actor, expected_status="REVISION_DRAFT", confirm_ppic=True)
        self.plan.refresh_from_db()

    def test_edit_only_cannot_delete_even_with_post(self):
        self.revise()
        self.actor.module_access = {"operation": "edit"}
        self.actor.save()
        self.assertNotContains(self.client.get(self.list_url), f'action="{self.url}"')
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 403)
        self.scenario.refresh_from_db()

    def test_stale_forms_and_approved_scenario_are_blocked(self):
        self.revise()
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.post(self.url)
        self.scenario.refresh_from_db()
        self.assertEqual(self.scenario.status, "REVISION_DRAFT")
        approve_scenario(self.scenario.pk, self.actor)
        self.client.post(self.url, self.confirm)
        self.client.post(self.url, {"expected_status": "APPROVED"})
        self.scenario.refresh_from_db()
        self.assertEqual(self.scenario.status, "APPROVED")

    def test_audit_failure_rolls_back_including_ppic_link(self):
        self.revise()
        with patch("merchandising.services.workflows.record_audit", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                delete_draft_scenario(self.scenario.pk, self.actor, expected_status="REVISION_DRAFT", confirm_ppic=True)
        self.req.refresh_from_db()
        self.assertEqual(self.req.incoming_plan_id, self.plan.pk)
        self.scenario.refresh_from_db()
        self.plan.refresh_from_db()

    def test_ppic_link_requires_specific_warning_before_deletion(self):
        self.revise()
        response = self.client.post(self.url, {"expected_status": "REVISION_DRAFT"}, follow=True)
        self.assertContains(response, "periksa dampak penghapusan")
        self.req.refresh_from_db()
        self.assertEqual(self.req.incoming_plan_id, self.plan.pk)

    def test_a_scenario_used_as_replacement_cannot_be_deleted(self):
        self.revise(qty=0)
        ProjectionScenario.objects.create(
            name="Original", created_by=self.actor, start_month=self.month, end_month=self.month,
            status=ProjectionScenario.Status.SUPERSEDED, superseded_by=self.scenario,
        )
        self.assertContains(self.client.get(self.list_url), "Dirujuk scenario lain")
        self.client.post(self.url, self.confirm)
        self.scenario.refresh_from_db()
        self.projection.refresh_from_db()
